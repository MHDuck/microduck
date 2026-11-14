//! Request hand-off and measured PCM envelope for optional one-shot beak motion.

use std::sync::Mutex;
use std::time::{Duration, Instant};

use duck_ipc_proto::{AudioOp, AudioParams};
use serde::Serialize;

#[derive(Clone, Debug, Serialize)]
pub struct Status {
    pub accepted: bool,
    pub available: bool,
    pub mouth_audio: bool,
    pub stop_supported: bool,
    pub file_audio: bool,
    pub builtin_overrides: bool,
    pub playing: Option<String>,
    pub mouth: bool,
    pub state: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub reason: Option<String>,
}

impl Default for Status {
    fn default() -> Self {
        Self {
            accepted: true,
            available: false,
            mouth_audio: true,
            stop_supported: true,
            file_audio: true,
            builtin_overrides: true,
            playing: None,
            mouth: false,
            state: "idle",
            reason: None,
        }
    }
}

/// Opened and measured on the IPC thread; playback never reopens a replaceable path.
#[derive(Debug)]
pub struct Prepared {
    pub file: std::fs::File,
    pub envelope: Envelope,
}

#[derive(Default)]
struct State {
    pending: Option<(AudioParams, u64, Instant, Option<Prepared>)>,
    queue_error: Option<String>,
    status: Status,
    cancelled: bool,
    request_generation: u64,
    preparing: bool,
}

#[derive(Default)]
pub struct Audio {
    inner: Mutex<State>,
}

impl Audio {
    #[cfg(test)]
    pub fn request<'a>(
        &self,
        p: &AudioParams,
        available: bool,
        refusal: impl FnOnce() -> Option<&'a str>,
        mouth_generation: u64,
    ) -> Status {
        self.request_prepared(p, available, refusal, mouth_generation, || Ok(None))
    }

    pub fn request_prepared<'a>(
        &self,
        p: &AudioParams,
        available: bool,
        refusal: impl FnOnce() -> Option<&'a str>,
        mouth_generation: u64,
        prepare: impl FnOnce() -> Result<Option<Prepared>, String>,
    ) -> Status {
        let mut s = self.inner.lock().unwrap();
        let error = match p.op {
            AudioOp::Status | AudioOp::Stop
                if p.tag.is_some() || p.file_id.is_some() || p.mouth =>
            {
                Some("status/stop 不接受声音或嘴部联动参数")
            }
            AudioOp::Play if p.tag.is_some() == p.file_id.is_some() => {
                Some("play 必须且只能指定 tag 或 file_id 其中一个")
            }
            AudioOp::Play if !available => Some("板端音频未启用，无法播放声音"),
            AudioOp::Play => refusal(),
            _ => None,
        };
        if let Some(reason) = error {
            return Status {
                accepted: false,
                available,
                reason: Some(reason.into()),
                ..s.status.clone()
            };
        }
        if p.op != AudioOp::Status {
            s.request_generation = s.request_generation.wrapping_add(1);
            let generation = s.request_generation;
            s.pending = None;
            s.preparing = p.op == AudioOp::Play;
            s.status.state = "queued";
            s.queue_error = None;
            let requested = Instant::now();
            drop(s);
            // A slow WAV read must not hold the IO tick or resurrect a cancelled play.
            let prepared = if p.op == AudioOp::Play {
                prepare()
            } else {
                Ok(None)
            };
            s = self.inner.lock().unwrap();
            if generation != s.request_generation {
                return Status {
                    accepted: false,
                    available,
                    reason: Some("音频请求已被停止或更新的请求取消".into()),
                    ..s.status.clone()
                };
            }
            s.preparing = false;
            let prepared = if p.op == AudioOp::Play && requested.elapsed() >= Duration::from_secs(2)
            {
                Err("音频准备超过2秒，已取消，请重新播放".into())
            } else {
                prepared
            };
            let prepared = match prepared {
                Ok(prepared) => prepared,
                Err(reason) => {
                    s.queue_error = Some(reason.clone());
                    s.status.state = "error";
                    s.status.reason = Some(reason);
                    return Status {
                        accepted: false,
                        available,
                        ..s.status.clone()
                    };
                }
            };
            s.pending = Some((p.clone(), mouth_generation, requested, prepared));
            s.status = Status {
                available,
                state: "queued",
                // A stop has not completed yet: preserve the active owner until the IO tick.
                playing: if p.op == AudioOp::Play {
                    p.tag
                        .map(|t| t.as_str().into())
                        .or_else(|| p.file_id.clone())
                } else {
                    s.status.playing.clone()
                },
                mouth: if p.op == AudioOp::Play {
                    p.mouth
                } else {
                    s.status.mouth
                },
                ..Status::default()
            };
        }
        Status {
            available,
            ..s.status.clone()
        }
    }

    pub fn take(&self) -> Option<(AudioParams, u64, Option<Prepared>)> {
        self.take_at(Instant::now())
    }

    fn take_at(&self, now: Instant) -> Option<(AudioParams, u64, Option<Prepared>)> {
        let mut s = self.inner.lock().unwrap();
        let (params, generation, queued, prepared) = s.pending.take()?;
        if params.op == AudioOp::Play
            && now.saturating_duration_since(queued) >= Duration::from_secs(2)
        {
            let reason = "音频播放请求排队超过2秒，已取消，请重新播放";
            s.queue_error = Some(reason.into());
            s.status.state = "error";
            // The IO owner may still have an older clip playing; wait for its publication
            // before allowing speech to start listening again.
            s.status.reason = Some(reason.into());
            return None;
        }
        Some((params, generation, prepared))
    }

    pub fn publish(&self, mut status: Status) {
        let mut s = self.inner.lock().unwrap();
        // An IPC request can arrive while the IO tick is finishing the preceding sound.
        if s.pending.is_none() && !s.cancelled && !s.preparing {
            if let Some(reason) = &s.queue_error {
                status.state = "error";
                status.reason = Some(reason.clone());
            }
            s.status = status;
        }
    }

    pub fn while_idle<T>(&self, f: impl FnOnce() -> T) -> Option<T> {
        let s = self.inner.lock().unwrap();
        if s.status.playing.is_some() || s.status.state == "queued" {
            None
        } else {
            Some(f())
        }
    }

    pub fn cancel(&self) {
        let mut s = self.inner.lock().unwrap();
        s.cancelled = true;
        s.request_generation = s.request_generation.wrapping_add(1);
        s.preparing = false;
        s.pending = None;
        s.queue_error = None;
        s.status.state = "queued";
    }

    pub fn take_cancelled(&self) -> bool {
        std::mem::take(&mut self.inner.lock().unwrap().cancelled)
    }

    #[cfg(test)]
    pub fn busy(&self) -> bool {
        self.while_idle(|| ()).is_none()
    }
}

/// Twenty-millisecond RMS windows of the actual mono PCM that aplay receives.
/// Calculated once while loading the bank, never from the real-time control tick.
#[derive(Clone, Debug)]
pub struct Envelope {
    levels: Vec<f64>,
    duration: Duration,
}

impl Envelope {
    pub fn from_pcm(rate: u32, pcm: &[u8]) -> Self {
        let frames = (rate as usize / 50).max(1);
        let mut previous = 0.0;
        let levels = pcm
            .chunks(frames * 2)
            .map(|chunk| {
                let n = chunk.len() / 2;
                let squares = chunk
                    .chunks_exact(2)
                    .map(|b| {
                        let value = f64::from(i16::from_le_bytes([b[0], b[1]])) / 32768.0;
                        value * value
                    })
                    .sum::<f64>();
                let rms = (squares / n.max(1) as f64).sqrt();
                let goal = ((rms - 0.008) / 0.20).clamp(0.0, 0.9);
                let alpha = if goal > previous { 0.75 } else { 0.45 };
                previous += (goal - previous) * alpha;
                if previous < 0.005 {
                    previous = 0.0;
                }
                previous
            })
            .collect();
        Self {
            levels,
            duration: Duration::from_secs_f64(pcm.len() as f64 / 2.0 / f64::from(rate)),
        }
    }

    pub fn duration(&self) -> Duration {
        self.duration
    }

    pub fn at(&self, elapsed: Duration) -> f64 {
        if elapsed >= self.duration {
            return 0.0;
        }
        self.levels
            .get((elapsed.as_secs_f64() * 50.0) as usize)
            .copied()
            .unwrap_or(0.0)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use duck_ipc_proto::SoundTag;

    #[test]
    fn envelope_follows_pcm_energy_and_closes_after_file() {
        let mut samples = vec![0i16; 480];
        samples.extend(vec![12000; 480]);
        samples.extend(vec![0; 4800]);
        let pcm = samples
            .iter()
            .flat_map(|v| v.to_le_bytes())
            .collect::<Vec<_>>();
        let envelope = Envelope::from_pcm(24000, &pcm);
        assert_eq!(envelope.at(Duration::ZERO), 0.0);
        assert!(envelope.at(Duration::from_millis(20)) > 0.5);
        assert_eq!(envelope.at(Duration::from_millis(220)), 0.0);
        assert_eq!(envelope.at(Duration::from_secs(1)), 0.0);
        assert!(envelope.levels.iter().all(|v| *v >= 0.0 && *v <= 0.9));
    }

    #[test]
    fn status_is_read_only_and_queued_play_is_busy() {
        let audio = Audio::default();
        let status = audio.request(&AudioParams::default(), true, || None, 0);
        assert_eq!(status.state, "idle");
        assert!(audio.take().is_none());
        let play = AudioParams {
            op: AudioOp::Play,
            tag: Some(SoundTag::Greet),
            file_id: None,
            mouth: true,
        };
        assert!(
            !audio
                .request(&play, true, || Some("speech enabled"), 5)
                .accepted
        );
        assert!(audio.take().is_none());
        let queued = audio.request(&play, true, || None, 5);
        assert_eq!(queued.playing.as_deref(), Some("greet"));
        assert!(queued.mouth && audio.busy());
        audio.publish(Status::default());
        assert!(audio.busy(), "late publication must not erase queued play");
        assert_eq!(audio.take().map(|(p, g, _)| (p, g)), Some((play, 5)));
        audio.publish(Status::default());
        assert!(!audio.busy());
    }

    #[test]
    fn invalid_requests_cannot_enqueue_audio() {
        let audio = Audio::default();
        for params in [
            AudioParams {
                op: AudioOp::Play,
                ..AudioParams::default()
            },
            AudioParams {
                mouth: true,
                ..AudioParams::default()
            },
            AudioParams {
                op: AudioOp::Stop,
                tag: Some(SoundTag::Chirp),
                file_id: None,
                mouth: false,
            },
            AudioParams {
                file_id: Some("custom-id".into()),
                ..AudioParams::default()
            },
            AudioParams {
                op: AudioOp::Play,
                tag: Some(SoundTag::Greet),
                file_id: Some("custom-id".into()),
                mouth: false,
            },
        ] {
            assert!(!audio.request(&params, true, || None, 0).accepted);
            assert!(audio.take().is_none());
        }
        let stop = AudioParams {
            op: AudioOp::Stop,
            ..AudioParams::default()
        };
        assert!(
            audio
                .request(&stop, false, || Some("speech enabled"), 0)
                .accepted
        );
    }
    #[test]
    fn relax_cancels_queued_play_without_a_new_mouth_target() {
        let audio = Audio::default();
        let play = AudioParams {
            op: AudioOp::Play,
            tag: Some(SoundTag::Greet),
            file_id: None,
            mouth: true,
        };
        audio.request(&play, true, || None, 5);
        audio.cancel();
        assert!(audio.take().is_none());
        assert!(audio.take_cancelled());
        assert!(!audio.take_cancelled());
        audio.publish(Status::default());
        assert!(!audio.busy());
    }
    #[test]
    fn stale_play_never_reaches_the_player_but_stop_does() {
        let audio = Audio::default();
        let play = AudioParams {
            op: AudioOp::Play,
            tag: Some(SoundTag::Greet),
            file_id: None,
            mouth: true,
        };
        audio.request(&play, true, || None, 3);
        let queued = audio.inner.lock().unwrap().pending.as_ref().unwrap().2;
        assert!(audio.take_at(queued + Duration::from_secs(2)).is_none());
        assert!(
            audio.busy(),
            "only the IO owner can confirm that playback is idle"
        );
        audio.publish(Status::default());
        let status = audio.request(&AudioParams::default(), true, || None, 3);
        assert_eq!(status.state, "error");
        assert!(status.reason.unwrap().contains("2秒"));
        assert!(!status.mouth);
        assert_eq!(status.playing, None);
        let stop = AudioParams {
            op: AudioOp::Stop,
            ..AudioParams::default()
        };
        audio.request(&stop, true, || None, 3);
        let queued = audio.inner.lock().unwrap().pending.as_ref().unwrap().2;
        assert_eq!(
            audio
                .take_at(queued + Duration::from_secs(10))
                .map(|(p, g, _)| (p, g)),
            Some((stop, 3))
        );
        audio.publish(Status::default());
        assert_eq!(
            audio
                .request(&AudioParams::default(), true, || None, 3)
                .state,
            "idle"
        );
    }

    #[test]
    fn stop_during_file_preparation_never_resurrects_playback() {
        let audio = Audio::default();
        let play = AudioParams {
            op: AudioOp::Play,
            file_id: Some("custom-id".into()),
            ..AudioParams::default()
        };
        let stop = AudioParams {
            op: AudioOp::Stop,
            ..AudioParams::default()
        };
        let result = audio.request_prepared(
            &play,
            true,
            || None,
            0,
            || {
                audio.publish(Status::default());
                assert!(audio.busy(), "loading still reserves the playback channel");
                assert!(audio.request(&stop, true, || None, 0).accepted);
                Ok(None)
            },
        );
        assert!(!result.accepted);
        assert_eq!(audio.take().map(|(p, _, _)| p), Some(stop));
    }

    #[test]
    fn failed_or_cancelled_preparation_cannot_queue_a_file() {
        let audio = Audio::default();
        let play = AudioParams {
            op: AudioOp::Play,
            file_id: Some("missing-id".into()),
            ..AudioParams::default()
        };
        let failed = audio.request_prepared(&play, true, || None, 0, || Err("file missing".into()));
        assert!(!failed.accepted);
        assert_eq!(failed.reason.as_deref(), Some("file missing"));
        assert!(audio.take().is_none());
        let cancelled = audio.request_prepared(
            &play,
            true,
            || None,
            0,
            || {
                audio.cancel();
                Ok(None)
            },
        );
        assert!(!cancelled.accepted);
        assert!(audio.take().is_none());
    }

    #[test]
    fn preparation_time_is_included_in_the_play_request_deadline() {
        let audio = Audio::default();
        let play = AudioParams {
            op: AudioOp::Play,
            file_id: Some("custom-id".into()),
            ..AudioParams::default()
        };
        let result = audio.request_prepared(
            &play,
            true,
            || None,
            0,
            || {
                std::thread::sleep(Duration::from_millis(2010));
                Ok(None)
            },
        );
        assert!(!result.accepted);
        assert!(result.reason.unwrap().contains("2秒"));
        assert!(audio.take().is_none());
    }
}
