//! All changes to a board's conversation are serialized on one LocalSet.
//! RPCs never wait for activation, the network, or the speaker.
use crate::cloud::{self, Config, Session};
use duck_ipc_proto::{Error, VoiceChatParams as Op, code};
use serde::Serialize;
use serde_json::{Value, json};
use std::{
    cell::RefCell,
    collections::VecDeque,
    rc::Rc,
    time::{Duration, Instant},
};
use tokio::{sync::mpsc, task::JoinHandle, time::timeout};

pub type Failure = &'static str;
type Reply = Result<Value, Error>;
type Shared = Rc<RefCell<State>>;

#[derive(Serialize)]
pub struct Turn {
    turn_id: String,
    #[serde(skip)]
    input: String,
    pub state: &'static str,
    pub reply_text: String,
    pub truncated: bool,
    pub emotion: Option<String>,
    pub failure: Option<Failure>,
}

impl Turn {
    fn running(&self) -> bool {
        matches!(self.state, "thinking" | "speaking")
    }

    pub fn sentence(&mut self, s: &str) {
        if self.truncated {
            return;
        }
        for c in s.chars() {
            if self.reply_text.len() + c.len_utf8() > 4096 {
                self.truncated = true;
                break;
            }
            self.reply_text.push(c);
        }
    }
}

struct State {
    phase: &'static str,
    activation: Option<(String, Instant)>,
    error: Option<Failure>,
    turns: VecDeque<Turn>,
    jobs: Option<mpsc::Sender<String>>,
    worker: Option<JoinHandle<()>>,
}

impl State {
    fn stop(&mut self) {
        // The task owns its cloud socket and a kill_on_drop player. A cancelled
        // session cannot feed a late frame or callback to the next turn.
        if let Some(handle) = self.worker.take() {
            handle.abort();
        }
        self.jobs = None;
        self.activation = None;
        self.error = None;
        self.phase = "disabled";
        if let Some(t) = self.turns.back_mut().filter(|t| t.running()) {
            t.state = "cancelled";
        }
    }

    fn snapshot(&mut self) -> Value {
        if self
            .activation
            .as_ref()
            .is_some_and(|(_, until)| Instant::now() >= *until)
        {
            self.activation = None;
            self.phase = "error";
            self.error = Some("CODE_EXPIRED");
        }
        json!({
            "enabled": self.phase != "disabled",
            "state": self.phase,
            "activation_code": self.activation.as_ref().map(|(code,_)| code),
            "error": self.error,
            "turn": self.turns.back()
        })
    }
}

fn error(code: i32, reason: &str) -> Error {
    Error::new(code, reason)
}

#[derive(Clone)]
pub struct Service {
    cfg: Rc<Config>,
    state: Shared,
}

impl Service {
    pub fn new(cfg: Config) -> Self {
        Self {
            cfg: Rc::new(cfg),
            state: Rc::new(RefCell::new(State {
                phase: "disabled",
                activation: None,
                error: None,
                turns: VecDeque::new(),
                jobs: None,
                worker: None,
            })),
        }
    }

    fn start(&self, state: &mut State) {
        state.stop();
        state.phase = "checking";
        let (send, rx) = mpsc::channel(1);
        state.jobs = Some(send);
        let cfg = self.cfg.clone();
        let shared = self.state.clone();
        state.worker = Some(tokio::task::spawn_local(async move {
            if let Err(e) = run(&cfg, &shared, rx).await {
                let mut state = shared.borrow_mut();
                state.phase = "error";
                state.error = Some(e);
                if let Some(t) = state.turns.back_mut().filter(|t| t.running()) {
                    t.state = "failed";
                    t.failure = Some(e);
                }
            }
        }));
    }

    pub fn call(&self, op: Op) -> Reply {
        let key = match &op {
            Op::Enable { key }
            | Op::Disable { key }
            | Op::Restart { key }
            | Op::Status { key }
            | Op::Submit { key, .. }
            | Op::Turn { key, .. }
            | Op::Cancel { key, .. } => key,
        };
        if key != &self.cfg.access_key {
            return Err(error(code::PERMISSION_DENIED, "ACCESS_DENIED"));
        }
        let mut state = self.state.borrow_mut();
        match op {
            Op::Status { .. } => (),
            Op::Enable { .. } => {
                if state.phase == "disabled" {
                    self.start(&mut state);
                }
            }
            Op::Restart { .. } => {
                if state.phase == "disabled" {
                    return Err(error(code::BUSY, "DISABLED"));
                }
                self.start(&mut state);
            }
            Op::Disable { .. } => state.stop(),
            Op::Turn { turn_id, .. } => {
                return state
                    .turns
                    .iter()
                    .find(|t| t.turn_id == turn_id)
                    .map(|t| json!(t))
                    .ok_or_else(|| error(code::INVALID_PARAMS, "TURN_NOT_FOUND"));
            }
            Op::Cancel { turn_id, .. } => {
                if !state
                    .turns
                    .back()
                    .is_some_and(|t| t.running() && t.turn_id == turn_id)
                {
                    return Err(error(code::INVALID_PARAMS, "NOT_ACTIVE"));
                }
                // A new hello after interruption isolates untagged binary audio.
                self.start(&mut state);
            }
            Op::Submit { turn_id, text, .. } => {
                let text = text.trim();
                if turn_id.is_empty()
                    || turn_id.len() > 64
                    || !turn_id
                        .bytes()
                        .all(|c| c.is_ascii_alphanumeric() || b"_-".contains(&c))
                    || text.is_empty()
                    || text.len() > 1024
                    || text
                        .chars()
                        .any(|c| c.is_control() && !matches!(c, '\n' | '\t'))
                {
                    return Err(error(code::INVALID_PARAMS, "INVALID_TEXT_OR_ID"));
                }
                if let Some(t) = state.turns.iter().find(|t| t.turn_id == turn_id) {
                    return if t.input == text {
                        Ok(json!(t))
                    } else {
                        Err(error(code::INVALID_PARAMS, "TURN_CONFLICT"))
                    };
                }
                if !matches!(state.phase, "ready" | "standby") {
                    return Err(error(
                        code::BUSY,
                        match state.phase {
                            "disabled" => "DISABLED",
                            "needs_binding" => "NEEDS_BINDING",
                            "thinking" | "speaking" => "BUSY",
                            _ => "NOT_READY",
                        },
                    ));
                }
                state
                    .jobs
                    .as_ref()
                    .ok_or_else(|| error(code::INTERNAL_ERROR, "WORKER_DOWN"))?
                    .try_send(text.to_owned())
                    .map_err(|_| error(code::BUSY, "WORKER_DOWN"))?;
                if state.turns.len() == 32 {
                    state.turns.pop_front();
                }
                state.phase = "thinking";
                state.turns.push_back(Turn {
                    turn_id,
                    input: text.to_owned(),
                    state: "thinking",
                    reply_text: String::new(),
                    truncated: false,
                    emotion: None,
                    failure: None,
                });
                return Ok(json!(state.turns.back()));
            }
        }
        Ok(state.snapshot())
    }
}

async fn run(
    cfg: &Config,
    state: &Shared,
    mut jobs: mpsc::Receiver<String>,
) -> Result<(), Failure> {
    let credentials = match cloud::activate(cfg).await? {
        cloud::Activation::Code(code) => {
            let mut s = state.borrow_mut();
            s.activation = Some((code, Instant::now() + Duration::from_secs(300)));
            s.phase = "needs_binding";
            return Ok(());
        }
        cloud::Activation::Granted(c) => c,
    };
    state.borrow_mut().phase = "connecting";
    let mut session = Some(Session::connect(cfg, &credentials).await?);
    state.borrow_mut().phase = "ready";
    loop {
        // If the server times out an idle connection, reconnect on the next
        // explicit submit. Never retry a message whose delivery is uncertain.
        let input = if let Some(link) = session.as_mut() {
            tokio::select! {
                biased;
                text = jobs.recv() => text,
                _ = link.idle() => {
                    session = None;
                    state.borrow_mut().phase = "standby";
                    continue;
                }
            }
        } else {
            jobs.recv().await
        };
        let Some(text) = input else { return Ok(()) };
        if session.is_none() {
            session = Some(Session::connect(cfg, &credentials).await?);
        }
        let link = session.as_mut().unwrap();
        let result = timeout(
            Duration::from_secs(90),
            link.chat(cfg, &text, |event| {
                let mut s = state.borrow_mut();
                let t = s.turns.back_mut().unwrap();
                match event {
                    cloud::Event::Sentence(text) => t.sentence(text),
                    cloud::Event::Emotion(mood) => {
                        t.emotion = Some(mood.chars().take(32).collect())
                    }
                    cloud::Event::Audio => {
                        t.state = "speaking";
                        s.phase = "speaking";
                    }
                }
            }),
        )
        .await
        .map_err(|_| "TURN_TIMEOUT")?;
        result?;
        let mut s = state.borrow_mut();
        s.turns.back_mut().unwrap().state = "completed";
        s.phase = "ready";
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn expired_codes_disappear_without_leaking_details() {
        let mut state = State {
            phase: "needs_binding",
            activation: Some(("001234".into(), Instant::now())),
            error: None,
            turns: VecDeque::new(),
            jobs: None,
            worker: None,
        };
        let status = state.snapshot();
        assert!(status["activation_code"].is_null());
        assert_eq!(status["error"], "CODE_EXPIRED");
        assert!(state.activation.is_none());
    }

    #[test]
    fn bounded_subtitles_keep_a_utf8_prefix_and_omit_input() {
        let mut t = Turn {
            turn_id: "id".into(),
            input: "not public".into(),
            state: "speaking",
            reply_text: "a".repeat(4095),
            truncated: false,
            emotion: None,
            failure: None,
        };
        t.sentence("鸭");
        t.sentence("b");
        assert!(t.truncated);
        assert_eq!(t.reply_text.len(), 4095);
        assert!(json!(t).get("input").is_none());
    }
}
