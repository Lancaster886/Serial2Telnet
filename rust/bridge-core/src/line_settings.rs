use crate::{BridgeConfig, DataBits};
use serde::{Deserialize, Serialize};
use std::io;
use tokio_serial::SerialStream;

// Existing variant names are also the v0.5 on-disk representation.
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub enum StopBits {
    One,
    OnePointFive,
    Two,
}
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub enum Parity {
    None,
    Odd,
    Even,
    Mark,
    Space,
}
#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub enum FlowControl {
    None,
    Hardware,
    Software,
    DsrDtr,
}

pub fn open(c: &BridgeConfig) -> io::Result<SerialStream> {
    if c.stop_bits == StopBits::OnePointFive && c.data_bits != DataBits::Five {
        return Err(io::Error::new(
            io::ErrorKind::InvalidInput,
            "1.5 stop bits requires 5 data bits",
        ));
    }
    if c.flow_control == FlowControl::DsrDtr && !cfg!(windows) {
        return Err(io::Error::new(
            io::ErrorKind::Unsupported,
            "DSR/DTR hardware flow control requires Windows",
        ));
    }
    let builder = serialport::new(&c.device, c.baud_rate)
        .data_bits(c.data_bits)
        .parity(match c.parity {
            Parity::Odd => serialport::Parity::Odd,
            Parity::Even => serialport::Parity::Even,
            _ => serialport::Parity::None,
        })
        .stop_bits(
            if c.stop_bits == StopBits::Two
                || (cfg!(target_os = "linux") && c.stop_bits == StopBits::OnePointFive)
            {
                serialport::StopBits::Two
            } else {
                serialport::StopBits::One
            },
        )
        .flow_control(match c.flow_control {
            FlowControl::Hardware => serialport::FlowControl::Hardware,
            FlowControl::Software => serialport::FlowControl::Software,
            _ => serialport::FlowControl::None,
        });
    let port = SerialStream::open(&builder)?;
    if matches!(c.parity, Parity::Mark | Parity::Space)
        || c.flow_control == FlowControl::DsrDtr
        || c.stop_bits == StopBits::OnePointFive
    {
        apply_native(&port, c)?;
    }
    Ok(port)
}

#[cfg(target_os = "linux")]
fn apply_native(port: &SerialStream, c: &BridgeConfig) -> io::Result<()> {
    use std::os::fd::AsRawFd;
    let fd = port.as_raw_fd();
    // The fd is borrowed from the live port; termios is initialized by tcgetattr.
    unsafe {
        let mut term = std::mem::zeroed();
        if libc::tcgetattr(fd, &mut term) != 0 {
            return Err(io::Error::last_os_error());
        }
        if matches!(c.parity, Parity::Mark | Parity::Space) {
            term.c_cflag |= libc::PARENB | libc::CMSPAR;
            if c.parity == Parity::Mark {
                term.c_cflag |= libc::PARODD;
            } else {
                term.c_cflag &= !libc::PARODD;
            }
            if libc::tcsetattr(fd, libc::TCSANOW, &term) != 0 {
                return Err(io::Error::last_os_error());
            }
        }
        if libc::tcgetattr(fd, &mut term) != 0 {
            return Err(io::Error::last_os_error());
        }
        if matches!(c.parity, Parity::Mark | Parity::Space)
            && (term.c_cflag & (libc::PARENB | libc::CMSPAR) != libc::PARENB | libc::CMSPAR
                || (term.c_cflag & libc::PARODD != 0) != (c.parity == Parity::Mark))
            || c.stop_bits == StopBits::OnePointFive
                && (term.c_cflag & libc::CSIZE != libc::CS5 || term.c_cflag & libc::CSTOPB == 0)
        {
            return Err(io::Error::new(
                io::ErrorKind::Unsupported,
                "serial driver did not accept requested line format",
            ));
        }
    }
    Ok(())
}

#[cfg(windows)]
fn apply_native(port: &SerialStream, c: &BridgeConfig) -> io::Result<()> {
    use std::os::windows::io::AsRawHandle;
    use windows_sys::Win32::Devices::Communication::*;
    let handle = port.as_raw_handle();
    let mut state = DCB {
        DCBlength: std::mem::size_of::<DCB>() as u32,
        ..Default::default()
    };
    // Both calls operate on our borrowed, exclusively held COM handle.
    unsafe {
        if GetCommState(handle, &mut state) == 0 {
            return Err(io::Error::last_os_error());
        }
        if matches!(c.parity, Parity::Mark | Parity::Space) {
            state.Parity = if c.parity == Parity::Mark {
                MARKPARITY
            } else {
                SPACEPARITY
            };
            state._bitfield |= 1 << 1;
        }
        if c.stop_bits == StopBits::OnePointFive {
            state.StopBits = ONE5STOPBITS;
        }
        if c.flow_control == FlowControl::DsrDtr {
            // fOutxDsrFlow and the two-bit fDtrControl = DTR_CONTROL_HANDSHAKE.
            state._bitfield = (state._bitfield & !(3 << 4)) | (1 << 3) | (2 << 4);
        }
        if SetCommState(handle, &state) == 0 {
            return Err(io::Error::last_os_error());
        }
    }
    Ok(())
}

#[cfg(not(any(windows, target_os = "linux")))]
fn apply_native(_: &SerialStream, _: &BridgeConfig) -> io::Result<()> {
    Err(io::Error::new(
        io::ErrorKind::Unsupported,
        "extended serial format not supported on this platform",
    ))
}
