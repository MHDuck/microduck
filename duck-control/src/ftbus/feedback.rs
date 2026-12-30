//! HD1910 group reads. A reply's ID, never its arrival index, selects the joint.
//! Only a complete, validated transaction can leave this module.

use super::{JOINT_IDS, NUM_JOINTS, READ_TIMEOUT, TICK_READ_ADDR, TICK_READ_LEN};
use crate::io::{IoError, Result};
use serialport::{ClearBuffer, SerialPort};
use std::io::ErrorKind;
use std::time::Instant;

const OVERHEAD: usize = 6; // FF FF, ID, length, status, checksum

fn checksum(bytes: &[u8]) -> u8 {
    !bytes.iter().copied().fold(0u8, u8::wrapping_add)
}

fn request(ids: &[u8; NUM_JOINTS], length: u8) -> [u8; NUM_JOINTS + 8] {
    let mut packet = [0; NUM_JOINTS + 8];
    packet[..7].copy_from_slice(&[
        0xff,
        0xff,
        0xfe,
        NUM_JOINTS as u8 + 4,
        0x82,
        TICK_READ_ADDR,
        length,
    ]);
    packet[7..7 + NUM_JOINTS].copy_from_slice(ids);
    packet[7 + NUM_JOINTS] = checksum(&packet[2..7 + NUM_JOINTS]);
    packet
}

fn parse<const N: usize>(bytes: &[u8]) -> Result<[[u8; N]; NUM_JOINTS]> {
    let mut blocks = [[0; N]; NUM_JOINTS];
    let mut seen = [false; NUM_JOINTS];
    for packet in bytes.chunks(N + OVERHEAD) {
        if !packet.starts_with(&[0xff, 0xff]) || packet.len() < 4 {
            return Err(IoError::Bus("同步读帧头错误或不完整".into()));
        }
        let id = packet[2];
        let Some(joint) = JOINT_IDS.iter().position(|&expected| id == expected) else {
            return Err(IoError::Bus(format!("同步读收到未请求的 ID {id}")));
        };
        if packet[3] as usize != N + 2 || packet.len() != N + OVERHEAD {
            return Err(IoError::Servo {
                id,
                detail: format!(
                    "同步读回包长度异常，期望 {} 字节，收到 {} 字节，长度字段 {}",
                    N + OVERHEAD,
                    packet.len(),
                    packet[3]
                ),
            });
        }
        if checksum(&packet[2..5 + N]) != packet[5 + N] {
            return Err(IoError::Servo {
                id,
                detail: "同步读回包校验和错误".into(),
            });
        }
        if seen[joint] {
            return Err(IoError::Servo {
                id,
                detail: "同步读收到重复 ID，请检查舵机编号和总线".into(),
            });
        }
        seen[joint] = true;
        blocks[joint].copy_from_slice(&packet[5..5 + N]);
    }
    if !seen.iter().all(|&present| present) {
        let missing: Vec<_> = JOINT_IDS
            .iter()
            .copied()
            .zip(seen)
            .filter_map(|(id, present)| (!present).then_some(id))
            .collect();
        return Err(match missing.as_slice() {
            &[id] => IoError::Servo {
                id,
                detail: "同步读超时，未收到这颗舵机的回包".into(),
            },
            _ => IoError::Bus(format!("同步读超时，缺少 ID {missing:?} 的回包")),
        });
    }
    Ok(blocks)
}

// The extra byte detects trailing data without relying on a second read.
fn exchange(
    port: &mut dyn SerialPort,
    request: &[u8],
    buffer: &mut [u8],
    deadline: Instant,
) -> Result<usize> {
    let port_error = |e| IoError::Bus(format!("舵机串口异常：{e}"));
    port.clear(ClearBuffer::Input).map_err(port_error)?;
    let expected = buffer.len() - 1;
    let mut received = 0;
    let original_timeout = port.timeout();
    // One time budget for the entire group or diagnostic sweep, even on fragmented reads.
    let result = (|| {
        let Some(remaining) = deadline.checked_duration_since(Instant::now()) else {
            return Ok(0);
        };
        port.set_timeout(remaining).map_err(port_error)?;
        port.write_all(request)
            .map_err(|e| IoError::Bus(format!("发送读取请求失败：{e}")))?;
        while received < expected {
            let Some(remaining) = deadline.checked_duration_since(Instant::now()) else {
                break;
            };
            port.set_timeout(remaining).map_err(port_error)?;
            match port.read(&mut buffer[received..]) {
                Ok(0) => break,
                Ok(n) => received += n,
                Err(e) if e.kind() == ErrorKind::Interrupted => continue,
                Err(e) if e.kind() == ErrorKind::TimedOut => break,
                Err(e) => return Err(IoError::Bus(format!("接收舵机回包失败：{e}"))),
            }
        }
        if received > expected || port.bytes_to_read().map_err(port_error)? != 0 {
            return Err(IoError::Bus(
                "收到额外回包，请检查重复 ID 或串口占用".into(),
            ));
        }
        Ok(received)
    })();
    port.set_timeout(original_timeout).map_err(port_error)?;
    result
}

pub(super) fn read<const N: usize>(
    port: &mut dyn SerialPort,
    ids: &[u8; NUM_JOINTS],
) -> Result<[[u8; N]; NUM_JOINTS]> {
    const { assert!(N == 2 || N == TICK_READ_LEN as usize) };
    let mut buffer = [0; (TICK_READ_LEN as usize + OVERHEAD) * NUM_JOINTS + 1];
    let expected = (N + OVERHEAD) * NUM_JOINTS;
    let received = exchange(
        port,
        &request(ids, N as u8),
        &mut buffer[..=expected],
        Instant::now() + READ_TIMEOUT,
    )?;
    parse(&buffer[..received])
}

/// Probe one servo for diagnostics only. No position from this operation reaches motion control.
pub(super) fn probe(port: &mut dyn SerialPort, id: u8, deadline: Instant) -> Result<()> {
    let mut packet = [0xff, 0xff, id, 4, 2, TICK_READ_ADDR, TICK_READ_LEN, 0];
    packet[7] = checksum(&packet[2..7]);
    const LEN: usize = TICK_READ_LEN as usize + OVERHEAD;
    let mut reply = [0; LEN + 1];
    let received = exchange(port, &packet, &mut reply, deadline)?;
    if received != LEN {
        return Err(IoError::Bus(format!(
            "单独读取超时，收到 {received}/{LEN} 字节"
        )));
    }
    if reply[..4] != [0xff, 0xff, id, TICK_READ_LEN + 2]
        || checksum(&reply[2..LEN - 1]) != reply[LEN - 1]
    {
        return Err(IoError::Bus("单独读取时回包不匹配或校验失败".into()));
    }
    super::decode_joint_block(&reply[5..LEN - 1]).map(|_| ())
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::ftbus::sorted_ids;

    fn reply(id: u8, length: usize) -> Vec<u8> {
        let mut bytes = vec![0xff, 0xff, id, length as u8 + 2, 0];
        bytes.extend((0..length).map(|i| id.wrapping_add(i as u8)));
        // Construct the checksum independently of the production helper.
        bytes.push(255 - (bytes[2..].iter().map(|&b| u32::from(b)).sum::<u32>() as u8));
        bytes
    }

    fn reordered<const N: usize>() -> Vec<u8> {
        sorted_ids()
            .into_iter()
            .rev()
            .flat_map(|id| reply(id, N))
            .collect()
    }

    #[test]
    fn both_read_sizes_restore_joint_order_from_status_ids() {
        let positions = parse::<2>(&reordered::<2>()).unwrap();
        let samples = parse::<15>(&reordered::<15>()).unwrap();
        for (joint, id) in JOINT_IDS.into_iter().enumerate() {
            assert_eq!(positions[joint], [id, id + 1]);
            assert_eq!(samples[joint], std::array::from_fn(|i| id + i as u8));
        }
        let frame = request(&sorted_ids(), 15);
        assert_eq!(frame[..7], [255, 255, 254, 19, 130, 56, 15]);
        assert_eq!(&frame[7..22], &sorted_ids());
        assert_eq!(
            frame[2..].iter().map(|&b| usize::from(b)).sum::<usize>() % 256,
            255
        );
    }

    #[test]
    fn partial_frames_never_supply_the_missing_joints() {
        let bytes = reordered::<15>();
        for end in 0..bytes.len() {
            assert!(parse::<15>(&bytes[..end]).is_err(), "accepted {end} bytes");
        }
        let mut missing = bytes.clone();
        missing.drain(..21);
        assert!(matches!(
            parse::<15>(&missing),
            Err(IoError::Servo { id: 34, .. })
        ));
        missing.extend_from_slice(&reply(34, 15));
        assert!(parse::<15>(&missing).is_ok());
    }

    #[test]
    fn corrupt_packets_wrong_ids_and_extra_replies_are_rejected() {
        let bytes = reordered::<15>();
        for index in 0..bytes.len() {
            let mut corrupt = bytes.clone();
            corrupt[index] ^= 1;
            assert!(parse::<15>(&corrupt).is_err(), "undetected byte {index}");
        }
        for id in [33, 200, 0xfe] {
            let mut bad_id = bytes.clone();
            bad_id[..21].copy_from_slice(&reply(id, 15));
            assert!(parse::<15>(&bad_id).is_err());
        }
        let mut extra = bytes;
        extra.extend_from_slice(&reply(34, 15));
        assert!(parse::<15>(&extra).is_err());
    }
}
