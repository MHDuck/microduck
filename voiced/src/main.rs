mod audio;
mod cloud;
mod service;

use duck_ipc_proto::{self as proto, Error, Request, Response, code};
use futures_util::{SinkExt, StreamExt};
use service::Service;
use std::{
    fs, io,
    os::unix::fs::{FileTypeExt, PermissionsExt},
    sync::Arc,
    time::Duration,
};
use tokio::{
    io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader},
    net::{TcpListener, TcpStream, UnixListener, UnixStream},
    sync::Semaphore,
    time::timeout,
};
use tokio_tungstenite::{
    accept_hdr_async_with_config,
    tungstenite::{
        handshake::server,
        protocol::{Message, WebSocketConfig},
    },
};

const LIMIT: usize = 8192;

fn dispatch(service: &Service, raw: &str) -> Response {
    let Ok(req) = serde_json::from_str::<Request>(raw) else {
        return Response::err(None, Error::new(code::PARSE_ERROR, "INVALID_JSON"));
    };
    if req.jsonrpc != "2.0" || req.id.is_none() {
        return Response::err(req.id, Error::new(code::INVALID_REQUEST, "ID_REQUIRED"));
    }
    // This listener can never forward a robot.*, app.control or system.* call.
    if req.method != proto::method::VOICE_CHAT {
        return Response::err(req.id, Error::new(code::METHOD_NOT_FOUND, "VOICE_ONLY"));
    }
    let Ok(proto::Call::VoiceChat(op)) = req.as_call() else {
        return Response::err(req.id, Error::new(code::INVALID_PARAMS, "INVALID_PARAMS"));
    };
    match service.call(op) {
        Ok(v) => Response::ok(req.id, &v),
        Err(e) => Response::err(req.id, e),
    }
}

async fn ipc(service: Service, stream: UnixStream) -> io::Result<()> {
    let (read, mut write) = stream.into_split();
    let mut reader = BufReader::new(read);
    loop {
        let mut request = String::new();
        let count = (&mut reader)
            .take((LIMIT + 1) as u64)
            .read_line(&mut request)
            .await?;
        if count == 0 || count > LIMIT || !request.ends_with('\n') {
            return Ok(());
        }
        let mut reply = serde_json::to_vec(&dispatch(&service, &request))?;
        reply.push(b'\n');
        timeout(Duration::from_secs(3), write.write_all(&reply)).await??;
    }
}

async fn websocket(service: Service, stream: TcpStream) {
    let config = WebSocketConfig::default()
        .max_frame_size(Some(LIMIT))
        .max_message_size(Some(LIMIT));
    let handshake = accept_hdr_async_with_config(
        stream,
        |req: &server::Request, response: server::Response| {
            if req.uri() != "/api/voice"
                || req
                    .headers()
                    .get("origin")
                    .is_some_and(|o| o != "http://app.microduck.local")
            {
                let mut err = server::ErrorResponse::new(None);
                *err.status_mut() = tokio_tungstenite::tungstenite::http::StatusCode::FORBIDDEN;
                return Err(err);
            }
            Ok(response)
        },
        Some(config),
    );
    let Ok(Ok(mut ws)) = timeout(Duration::from_secs(5), handshake).await else {
        return;
    };
    while let Ok(Some(Ok(frame))) = timeout(Duration::from_secs(120), ws.next()).await {
        let response = match frame {
            Message::Text(s) => dispatch(&service, &s),
            Message::Binary(_) => {
                Response::err(None, Error::new(code::INVALID_REQUEST, "TEXT_ONLY"))
            }
            Message::Close(_) => break,
            _ => continue,
        };
        let Ok(reply) = serde_json::to_string(&response) else {
            break;
        };
        if !matches!(
            timeout(Duration::from_secs(3), ws.send(Message::text(reply))).await,
            Ok(Ok(()))
        ) {
            break;
        }
    }
}

async fn serve(cfg: cloud::Config) -> io::Result<()> {
    let tcp = TcpListener::bind(cfg.listen).await?;
    if fs::symlink_metadata(&cfg.socket).is_ok_and(|m| m.file_type().is_socket()) {
        if UnixStream::connect(&cfg.socket).await.is_ok() {
            return Err(io::Error::new(
                io::ErrorKind::AddrInUse,
                "voice socket already active",
            ));
        }
        fs::remove_file(&cfg.socket)?;
    }
    let unix = UnixListener::bind(&cfg.socket)?;
    fs::set_permissions(&cfg.socket, fs::Permissions::from_mode(0o660))?;
    let service = Service::new(cfg);
    let peers = Arc::new(Semaphore::new(12));
    let local = Arc::new(Semaphore::new(12));
    loop {
        tokio::select! {
            result = tcp.accept() => {
                let (socket,_) = result?;
                if let Ok(permit) = peers.clone().try_acquire_owned() {
                    let svc = service.clone();
                    tokio::task::spawn_local(async move {
                        let _permit = permit;
                        websocket(svc,socket).await;
                    });
                }
            }
            result = unix.accept() => {
                let (socket,_) = result?;
                if let Ok(permit) = local.clone().try_acquire_owned() {
                    let svc = service.clone();
                    tokio::task::spawn_local(async move {
                        let _permit = permit;
                        let _ = ipc(svc,socket).await;
                    });
                }
            }
        }
    }
}

#[tokio::main(flavor = "current_thread")]
async fn main() -> io::Result<()> {
    let path = std::env::args_os()
        .nth(1)
        .unwrap_or_else(|| "/etc/robot/voiced.json".into());
    let cfg: cloud::Config = serde_json::from_slice(&fs::read(path)?)
        .map_err(|_| io::Error::other("invalid voiced config JSON"))?;
    if !cfg.valid() {
        return Err(io::Error::other(
            "check voice key, identity, socket and TLS URLs",
        ));
    }
    tokio::task::LocalSet::new().run_until(serve(cfg)).await
}
