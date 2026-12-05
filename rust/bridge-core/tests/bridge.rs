use std::{net::SocketAddrV4, time::Duration};

use bridge_core::{Bridge, BridgeConfig, BridgeState};
use tokio::{
    runtime::Handle,
    time::{sleep, timeout},
};

async fn wait_until<T>(mut ready: impl FnMut() -> Option<T>) -> T {
    timeout(Duration::from_secs(3), async {
        loop {
            if let Some(value) = ready() {
                return value;
            }
            sleep(Duration::from_millis(5)).await;
        }
    })
    .await
    .expect("bridge did not reach the expected state")
}

#[tokio::test]
async fn failed_start_releases_listener_and_stop_is_repeatable() {
    let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    let listen: SocketAddrV4 = listener.local_addr().unwrap().to_string().parse().unwrap();
    drop(listener);
    let mut bridge = Bridge::start(
        BridgeConfig::new("/missing/serial2telnet-device".into(), listen),
        &Handle::current(),
    );
    let error = wait_until(|| match bridge.status().state {
        BridgeState::Failed(error) => Some(error),
        _ => None,
    })
    .await;
    assert!(error.contains("Serial"), "{error}");
    std::net::TcpListener::bind(listen).unwrap();
    bridge.stop().await.unwrap();
    bridge.stop().await.unwrap();
}

#[cfg(unix)]
#[tokio::test]
async fn forwards_between_a_real_pty_and_two_clients_then_releases_resources() {
    use serialport::{SerialPort, TTYPort};
    use std::io::{Read, Write};
    use tokio::{
        io::{AsyncReadExt, AsyncWriteExt},
        net::TcpStream,
    };

    let (mut master, slave) = TTYPort::pair().unwrap();
    let device = slave.name().unwrap();
    drop(slave);
    master.set_timeout(Duration::from_secs(2)).unwrap();

    let config = BridgeConfig::new(
        device.clone(),
        "127.0.0.1:0".parse::<SocketAddrV4>().unwrap(),
    );
    let mut bridge = Bridge::start(config.clone(), &Handle::current());
    let address = wait_until(|| match bridge.status().state {
        BridgeState::Running(address) => Some(address),
        BridgeState::Failed(error) => panic!("{error}"),
        _ => None,
    })
    .await;
    let mut first = TcpStream::connect(address).await.unwrap();
    let mut second = TcpStream::connect(address).await.unwrap();
    for client in [&mut first, &mut second] {
        let mut negotiation = [0; 21];
        timeout(Duration::from_secs(2), client.read_exact(&mut negotiation))
            .await
            .unwrap()
            .unwrap();
        assert_eq!(&negotiation[..3], &[255, 251, 1]);
    }
    wait_until(|| (bridge.status().clients == 2).then_some(())).await;

    master.write_all(b"a\xffb").unwrap();
    for client in [&mut first, &mut second] {
        let mut output = [0; 4];
        timeout(Duration::from_secs(2), client.read_exact(&mut output))
            .await
            .unwrap()
            .unwrap();
        assert_eq!(&output, b"a\xff\xffb");
    }
    let history = bridge.output_since(0);
    assert_eq!(
        (history.start, history.end, history.bytes.as_slice()),
        (0, 3, b"a\xffb".as_slice())
    );

    second.write_all(b"ok\r").await.unwrap();
    wait_until(|| (bridge.status().tx_bytes == 3).then_some(())).await;
    second.write_all(b"\n\xff\xffZ").await.unwrap();
    wait_until(|| (bridge.status().tx_bytes == 5).then_some(())).await;
    let mut input = [0; 5];
    master.read_exact(&mut input).unwrap();
    assert_eq!(&input, b"ok\r\xffZ");

    bridge.stop().await.unwrap();
    assert_eq!(bridge.status().state, BridgeState::Stopped);
    assert_eq!(bridge.status().clients, 0);
    assert_eq!(
        timeout(Duration::from_secs(2), first.read(&mut [0; 1]))
            .await
            .unwrap()
            .unwrap(),
        0
    );
    assert_eq!(
        timeout(Duration::from_secs(2), second.read(&mut [0; 1]))
            .await
            .unwrap()
            .unwrap(),
        0
    );
    let mut restarted = Bridge::start(
        BridgeConfig {
            listen: address,
            ..config
        },
        &Handle::current(),
    );
    wait_until(|| match restarted.status().state {
        BridgeState::Running(_) => Some(()),
        BridgeState::Failed(error) => panic!("{error}"),
        _ => None,
    })
    .await;
    restarted.stop().await.unwrap();
    serialport::new(device, 115_200).open().unwrap();
}
