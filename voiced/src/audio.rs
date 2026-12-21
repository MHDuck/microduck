//! Downlink only. Decode v1 raw Opus directly at 24 kHz and duplicate to stereo.
//! No capture, encoder, motion RPCs, shell interpolation or persistent audio files.
use crate::service::Failure;
use libloading::Library;
use std::{ffi::c_void, process::Stdio};
use tokio::{
    io::AsyncWriteExt,
    process::{Child, Command},
};

type Create = unsafe extern "C" fn(i32, i32, *mut i32) -> *mut c_void;
type Decode = unsafe extern "C" fn(*mut c_void, *const u8, i32, *mut i16, i32, i32) -> i32;
type Destroy = unsafe extern "C" fn(*mut c_void);

struct Decoder {
    _library: Library,
    handle: *mut c_void,
    decode: Decode,
    destroy: Destroy,
}

impl Decoder {
    fn new() -> Result<Self, Failure> {
        // SAFETY: fixed system soname, signatures from opus.h. Keep the library
        // alive until after destroy and use the decoder on this LocalSet only.
        unsafe {
            let lib = Library::new("libopus.so.0").map_err(|_| "OPUS_MISSING")?;
            let create = *lib
                .get::<Create>(b"opus_decoder_create")
                .map_err(|_| "OPUS_MISSING")?;
            let decode = *lib
                .get::<Decode>(b"opus_decode")
                .map_err(|_| "OPUS_MISSING")?;
            let destroy = *lib
                .get::<Destroy>(b"opus_decoder_destroy")
                .map_err(|_| "OPUS_MISSING")?;
            let mut error = 0;
            let handle = create(24000, 1, &mut error);
            if handle.is_null() {
                return Err("OPUS_INIT");
            }
            Ok(Self {
                _library: lib,
                handle,
                decode,
                destroy,
            })
        }
    }

    fn pcm(&mut self, packet: &[u8]) -> Result<Vec<u8>, Failure> {
        if packet.is_empty() || packet.len() > 4096 {
            return Err("BAD_OPUS");
        }
        let mut mono = [0i16; 2880]; // Max Opus packet duration = 120 ms.
        // SAFETY: valid handle, bounded packet, output sized for one channel.
        let n = unsafe {
            (self.decode)(
                self.handle,
                packet.as_ptr(),
                packet.len() as i32,
                mono.as_mut_ptr(),
                mono.len() as i32,
                0,
            )
        };
        if n <= 0 {
            return Err("BAD_OPUS");
        }
        let mut output = Vec::with_capacity(n as usize * 4);
        for sample in &mono[..n as usize] {
            let bytes = sample.to_le_bytes();
            output.extend_from_slice(&bytes);
            output.extend_from_slice(&bytes);
        }
        Ok(output)
    }
}

impl Drop for Decoder {
    fn drop(&mut self) {
        // SAFETY: exactly one owned, non-null decoder.
        unsafe {
            (self.destroy)(self.handle);
        }
    }
}

pub struct Player {
    child: Child,
    decoder: Decoder,
}

impl Player {
    pub fn open(device: &str) -> Result<Self, Failure> {
        let decoder = Decoder::new()?;
        let child = Command::new("aplay")
            .args([
                "-q", "-N", "-D", device, "-t", "raw", "-f", "S16_LE", "-r", "24000", "-c", "2",
            ])
            .stdin(Stdio::piped())
            .kill_on_drop(true)
            .spawn()
            .map_err(|_| "PLAYBACK_FAILED")?;
        Ok(Self { child, decoder })
    }

    pub async fn write(&mut self, frame: &[u8]) -> Result<(), Failure> {
        let pcm = self.decoder.pcm(frame)?;
        self.child
            .stdin
            .as_mut()
            .ok_or("PLAYBACK_FAILED")?
            .write_all(&pcm)
            .await
            .map_err(|_| "PLAYBACK_FAILED")
    }

    pub async fn finish(mut self) -> Result<(), Failure> {
        // EOF lets aplay drain ALSA. tts.stop alone is not proof of playback.
        drop(self.child.stdin.take());
        if self.child.wait().await.is_ok_and(|s| s.success()) {
            Ok(())
        } else {
            Err("PLAYBACK_FAILED")
        }
    }
}
