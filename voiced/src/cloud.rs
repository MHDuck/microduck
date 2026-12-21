//! XiaoZhi OTA and WebSocket protocol v1. Never forward arbitrary App JSON.
use crate::{audio::Player, service::Failure};
use futures_util::{SinkExt, StreamExt};
use serde::Deserialize;
use serde_json::{Value, json};
use std::{net::SocketAddr, path::PathBuf, time::Duration};
use tokio::{net::TcpStream, time::timeout};
use tokio_tungstenite::{
    MaybeTlsStream, WebSocketStream, connect_async_with_config,
    tungstenite::{
        client::IntoClientRequest,
        protocol::{Message, WebSocketConfig},
    },
};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Config {
    pub listen: SocketAddr,
    pub socket: PathBuf,
    pub access_key: String,
    pub device_id: String,
    pub client_id: String,
    pub ota_url: Option<String>,
    pub ws_url: String,
    pub ws_token: String,
    pub playback_device: String,
}

fn secure_endpoint(url: &str, protocol: &str) -> bool {
    reqwest::Url::parse(url).is_ok_and(|u| {
        u.scheme() == protocol
            || (u.scheme() == protocol.strip_suffix('s').unwrap_or(protocol)
                && matches!(u.host_str(), Some("127.0.0.1" | "localhost" | "[::1]")))
    })
}

impl Config {
    pub fn valid(&self) -> bool {
        (16..=128).contains(&self.access_key.len())
            && self.access_key.is_ascii()
            && !self.device_id.is_empty()
            && self.device_id != "unknown-device"
            && !self.client_id.is_empty()
            && self.client_id != "unknown-client"
            && !self.playback_device.is_empty()
            && self.socket.is_absolute()
            && self
                .ota_url
                .as_deref()
                .is_none_or(|url| secure_endpoint(url, "https"))
            && secure_endpoint(&self.ws_url, "wss")
    }
}

pub struct Credentials {
    url: String,
    token: String,
}
pub enum Activation {
    Code(String),
    Granted(Credentials),
}

fn parse_activation(cfg: &Config, reply: Value) -> Result<Activation, Failure> {
    if !reply.is_object() || !reply["error"].is_null() {
        return Err("OTA_INVALID");
    }
    if !reply["activation"].is_null() {
        let code = reply["activation"]["code"].as_str().ok_or("OTA_INVALID")?;
        if code.len() != 6 || !code.bytes().all(|c| c.is_ascii_digit()) {
            return Err("OTA_INVALID");
        }
        return Ok(Activation::Code(code.to_owned()));
    }
    // Linux client releases use their own WSS settings when OTA only
    // advertises MQTT. Never report ready until a complete WS hello.
    if !["websocket", "mqtt", "server_time", "firmware"]
        .iter()
        .any(|name| reply[*name].is_object())
    {
        return Err("OTA_INVALID");
    }
    let ws = &reply["websocket"];
    let url = ws["url"]
        .as_str()
        .filter(|s| !s.is_empty())
        .unwrap_or(&cfg.ws_url);
    if !secure_endpoint(url, "wss") {
        return Err("OTA_INVALID");
    }
    // A configured bearer must never follow an OTA redirect to another host.
    let fallback = if reqwest::Url::parse(url).map(|u| u.origin()).ok()
        == reqwest::Url::parse(&cfg.ws_url).map(|u| u.origin()).ok()
    {
        cfg.ws_token.as_str()
    } else {
        ""
    };
    let token = ws["token"]
        .as_str()
        .filter(|s| !s.is_empty())
        .unwrap_or(fallback);
    Ok(Activation::Granted(Credentials {
        url: url.into(),
        token: token.into(),
    }))
}

pub async fn activate(cfg: &Config) -> Result<Activation, Failure> {
    let Some(url) = &cfg.ota_url else {
        return Ok(Activation::Granted(Credentials {
            url: cfg.ws_url.clone(),
            token: cfg.ws_token.clone(),
        }));
    };
    let client = reqwest::Client::builder()
        .timeout(Duration::from_secs(12))
        .redirect(reqwest::redirect::Policy::none())
        .build()
        .map_err(|_| "OTA_UNAVAILABLE")?;
    let mut response = client
        .post(url)
        .header("Device-Id", &cfg.device_id)
        .header("Client-Id", &cfg.client_id)
        .header("User-Agent", "weidongshan1")
        .header("Accept-Language", "zh-CN")
        .json(&json!({
            "uuid":cfg.client_id, "application":{"name":"xiaozhi","version":"1.0.0"},
            "ota":{}, "board":{"type":"xiaozhi","name":"小智"}
        }))
        .send()
        .await
        .map_err(|_| "OTA_UNAVAILABLE")?;
    if !response.status().is_success() {
        return Err("OTA_HTTP");
    }
    let mut data = Vec::new();
    while let Some(chunk) = response.chunk().await.map_err(|_| "OTA_INVALID")? {
        if data.len() + chunk.len() > 65536 {
            return Err("OTA_INVALID");
        }
        data.extend_from_slice(&chunk);
    }
    parse_activation(
        cfg,
        serde_json::from_slice(&data).map_err(|_| "OTA_INVALID")?,
    )
}

type Link = WebSocketStream<MaybeTlsStream<TcpStream>>;
pub struct Session {
    ws: Link,
    id: String,
}

pub enum Event<'a> {
    Sentence(&'a str),
    Emotion(&'a str),
    Audio,
}

async fn next(ws: &mut Link) -> Result<Message, Failure> {
    loop {
        match ws.next().await {
            Some(Ok(msg @ (Message::Text(_) | Message::Binary(_)))) => return Ok(msg),
            Some(Ok(Message::Ping(_))) => ws.flush().await.map_err(|_| "DISCONNECTED")?,
            Some(Ok(Message::Pong(_))) => (),
            _ => return Err("DISCONNECTED"),
        }
    }
}

fn notice(msg: &Value) -> Failure {
    let text = msg["message"]
        .as_str()
        .unwrap_or_default()
        .to_ascii_lowercase();
    if text.contains("detect") || text.contains("唤醒词") || text.contains("wake word") {
        "TEXT_UNSUPPORTED"
    } else {
        "CLOUD_REJECTED"
    }
}

impl Session {
    pub async fn connect(cfg: &Config, credentials: &Credentials) -> Result<Self, Failure> {
        timeout(Duration::from_secs(15), Self::handshake(cfg, credentials))
            .await
            .map_err(|_| "HELLO_TIMEOUT")?
    }

    async fn handshake(cfg: &Config, credentials: &Credentials) -> Result<Self, Failure> {
        let mut req = credentials
            .url
            .as_str()
            .into_client_request()
            .map_err(|_| "WS_CONFIG")?;
        let headers = req.headers_mut();
        headers.insert("Device-Id", cfg.device_id.parse().map_err(|_| "WS_CONFIG")?);
        headers.insert("Client-Id", cfg.client_id.parse().map_err(|_| "WS_CONFIG")?);
        headers.insert("Protocol-Version", "1".parse().unwrap());
        if !credentials.token.is_empty() {
            let bearer = format!("Bearer {}", credentials.token.trim_start_matches("Bearer "));
            headers.insert("Authorization", bearer.parse().map_err(|_| "WS_CONFIG")?);
        }
        let limits = WebSocketConfig::default()
            .max_message_size(Some(65536))
            .max_frame_size(Some(65536));
        let (mut ws, _) = connect_async_with_config(req, Some(limits), true)
            .await
            .map_err(|e| match e {
                tokio_tungstenite::tungstenite::Error::Http(r)
                    if matches!(r.status().as_u16(), 401 | 403) =>
                {
                    "WS_AUTH"
                }
                _ => "WS_UNAVAILABLE",
            })?;
        ws.send(Message::text(json!({
            "type":"hello","version":1,"transport":"websocket",
            "audio_params":{"format":"opus","sample_rate":24000,"channels":1,"frame_duration":20}
        }).to_string())).await.map_err(|_|"DISCONNECTED")?;
        let Message::Text(raw) = next(&mut ws).await? else {
            return Err("BAD_HELLO");
        };
        let hello: Value = serde_json::from_str(&raw).map_err(|_| "BAD_HELLO")?;
        if hello["type"] != "hello"
            || hello["transport"] != "websocket"
            || (!hello["version"].is_null() && hello["version"] != 1)
        {
            return Err("BAD_HELLO");
        }
        let audio = &hello["audio_params"];
        if (!audio["format"].is_null() && audio["format"] != "opus")
            || (!audio["channels"].is_null() && audio["channels"] != 1)
        {
            return Err("BAD_AUDIO_FORMAT");
        }
        let id = hello["session_id"]
            .as_str()
            .filter(|s| !s.is_empty() && s.len() <= 256)
            .ok_or("BAD_HELLO")?;
        Ok(Self { ws, id: id.into() })
    }

    pub async fn idle(&mut self) {
        // Handle ping/pong. Close on unsolicited audio or other application
        // data instead of associating an unknown frame with a future turn.
        let _ = next(&mut self.ws).await;
    }

    pub async fn chat(
        &mut self,
        cfg: &Config,
        text: &str,
        mut update: impl FnMut(Event<'_>),
    ) -> Result<(), Failure> {
        self.ws
            .send(Message::text(
                json!({
                    "type":"listen","state":"detect","session_id":self.id,"text":text
                })
                .to_string(),
            ))
            .await
            .map_err(|_| "DISCONNECTED")?;
        let mut player: Option<Player> = None;
        let mut started = false;
        loop {
            match next(&mut self.ws).await? {
                Message::Text(raw) => {
                    let msg: Value = serde_json::from_str(&raw).map_err(|_| "BAD_EVENT")?;
                    if msg["session_id"].as_str().is_some_and(|s| s != self.id) {
                        return Err("WRONG_SESSION");
                    }
                    match msg["type"].as_str() {
                        Some("tts") => match msg["state"].as_str() {
                            Some("start") => started = true,
                            Some("sentence_start") => {
                                started = true;
                                if let Some(s) = msg["text"].as_str() {
                                    update(Event::Sentence(s));
                                }
                            }
                            Some("stop") => return player.ok_or("NO_AUDIO")?.finish().await,
                            _ => (),
                        },
                        Some("llm") => {
                            if let Some(s) = msg["emotion"].as_str() {
                                update(Event::Emotion(s));
                            }
                        }
                        Some("alert" | "error") => return Err(notice(&msg)),
                        Some("goodbye") => return Err("DISCONNECTED"),
                        _ => (), // No STT echo, MCP, IoT or system command execution.
                    }
                }
                Message::Binary(frame) if started => {
                    if player.is_none() {
                        player = Some(Player::open(&cfg.playback_device)?);
                    }
                    player.as_mut().unwrap().write(&frame).await?;
                    update(Event::Audio);
                }
                _ => return Err("BAD_EVENT"),
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn only_loopback_may_use_cleartext_upstream() {
        assert!(secure_endpoint("ws://127.0.0.1:8000/", "wss"));
        assert!(secure_endpoint("https://example.org", "https"));
        assert!(!secure_endpoint("ws://example.org", "wss"));
        assert!(!secure_endpoint("http://localhost.evil.invalid", "https"));
    }

    #[test]
    fn ota_never_conflates_an_error_or_malformed_code_with_activation() {
        let cfg = Config {
            listen: "127.0.0.1:8082".parse().unwrap(),
            socket: "/tmp/voice.sock".into(),
            access_key: "test-only-12345678".into(),
            device_id: "test".into(),
            client_id: "client".into(),
            ota_url: None,
            ws_url: "wss://a.example/test".into(),
            ws_token: "private".into(),
            playback_device: "default".into(),
        };
        for invalid in [
            json!({}),
            json!({"activation":{"code":""}}),
            json!({"activation":{"challenge":"v2"}}),
            json!({"error":"bad","mqtt":{}}),
        ] {
            assert!(parse_activation(&cfg, invalid).is_err());
        }
        let new_host = json!({"websocket":{"url":"wss://b.example/ws"}});
        let Activation::Granted(creds) = parse_activation(&cfg, new_host).unwrap() else {
            panic!()
        };
        assert!(creds.token.is_empty());
        let Activation::Granted(creds) = parse_activation(&cfg, json!({"mqtt":{}})).unwrap() else {
            panic!()
        };
        assert_eq!(creds.token, "private");
    }
}
