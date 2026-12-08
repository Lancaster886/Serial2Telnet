use std::net::SocketAddr;
use std::sync::atomic::{AtomicU64, Ordering};

use axum::body::Body;
use http_body_util::BodyExt;
use serde_json::{Value, json};
use tokio::{net::TcpStream, sync::oneshot, time::timeout};

use super::*;

const TOKEN: &str = "test-token";
const MCP_VERSION: &str = "2025-06-18";

struct Client {
    address: SocketAddr,
    session_header: Option<HeaderValue>,
    next_id: AtomicU64,
}

impl Client {
    async fn post(
        &self,
        payload: Value,
        token: Option<&str>,
    ) -> (StatusCode, axum::http::HeaderMap, Value) {
        let socket = TcpStream::connect(self.address).await.unwrap();
        let (mut sender, connection) = hyper::client::conn::http1::handshake(TokioIo::new(socket))
            .await
            .unwrap();
        tokio::spawn(connection);
        let mut request = Request::post("/mcp")
            .header("host", self.address.to_string())
            .header("connection", "close")
            .header("content-type", "application/json")
            .header("accept", "application/json, text/event-stream");
        if let Some(token) = token {
            request = request.header("authorization", format!("Bearer {token}"));
        }
        if let Some(session) = &self.session_header {
            request = request
                .header("mcp-session-id", session)
                .header("mcp-protocol-version", MCP_VERSION);
        }
        let response = sender
            .send_request(request.body(Body::from(payload.to_string())).unwrap())
            .await
            .unwrap();
        let (response, mut body) = response.into_parts();
        let mut data = Vec::new();
        while let Some(frame) = body.frame().await {
            if let Ok(bytes) = frame.unwrap().into_data() {
                data.extend_from_slice(&bytes);
            }
            if let Some(message) = String::from_utf8_lossy(&data).lines().find_map(|line| {
                serde_json::from_str::<Value>(line.strip_prefix("data:")?.trim())
                    .ok()
                    .filter(|value| value["id"].is_number())
            }) {
                return (response.status, response.headers, message);
            }
        }
        (
            response.status,
            response.headers,
            serde_json::from_slice(&data).unwrap_or(Value::Null),
        )
    }

    async fn initialize(&mut self) {
        let initialize = json!({ "jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": MCP_VERSION, "capabilities": {}, "clientInfo": { "name": "test", "version": "1" }
        }});
        assert_eq!(
            self.post(initialize.clone(), None).await.0,
            StatusCode::UNAUTHORIZED
        );
        assert_eq!(
            self.post(initialize.clone(), Some("wrong")).await.0,
            StatusCode::UNAUTHORIZED
        );
        let (status, headers, message) = self.post(initialize, Some(TOKEN)).await;
        assert_eq!(status, StatusCode::OK, "{message}");
        assert_eq!(message["result"]["protocolVersion"], MCP_VERSION);
        self.session_header = Some(headers["mcp-session-id"].clone());
        let (status, _, _) = self
            .post(
                json!({ "jsonrpc":"2.0", "method":"notifications/initialized" }),
                Some(TOKEN),
            )
            .await;
        assert_eq!(status, StatusCode::ACCEPTED);
    }

    async fn call(&self, name: &str, arguments: Value) -> Value {
        let id = self.next_id.fetch_add(1, Ordering::Relaxed);
        let (_, _, message) = self
            .post(
                json!({ "jsonrpc": "2.0", "id": id, "method": "tools/call",
            "params": { "name": name, "arguments": arguments } }),
                Some(TOKEN),
            )
            .await;
        assert!(
            message["result"]["structuredContent"].is_object(),
            "{message}"
        );
        message["result"]["structuredContent"].clone()
    }
}

#[tokio::test]
async fn authenticated_mcp_discovery_and_shutdown() {
    timeout(Duration::from_secs(10), async {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let mut client = Client {
            address,
            session_header: None,
            next_id: AtomicU64::new(3),
        };
        let cancel = CancellationToken::new();
        let (ready, started) = oneshot::channel();
        let service = tokio::spawn(serve_listener(
            listener,
            Config {
                auth_enabled: true,
                token: TOKEN.into(),
                ..Config::default()
            },
            Bridges::default(),
            cancel.clone(),
            ready,
        ));
        started.await.unwrap();
        client.initialize().await;
        let (status, _, discovery) = client
            .post(
                json!({ "jsonrpc": "2.0", "id": 2, "method": "tools/list" }),
                Some(TOKEN),
            )
            .await;
        assert_eq!(status, StatusCode::OK);
        let tools = discovery["result"]["tools"].as_array().unwrap();
        assert_eq!(tools.len(), 9);
        assert!(tools.iter().any(|tool| tool["name"] == "serial_execute"));
        assert_eq!(
            client
                .call("serial_attach", json!({ "port": "test-missing-device" }))
                .await["completion_reason"],
            "disconnected"
        );
        let idle = TcpStream::connect(address).await.unwrap();
        cancel.cancel();
        service.await.unwrap().unwrap();
        drop(idle);
        assert!(TcpStream::connect(address).await.is_err());
        let restart = CancellationToken::new();
        let (ready, started) = oneshot::channel();
        let service = tokio::spawn(serve(
            Config {
                port: address.port(),
                auth_enabled: true,
                token: TOKEN.into(),
                ..Config::default()
            },
            Bridges::default(),
            restart.clone(),
            ready,
        ));
        started.await.unwrap();
        client.session_header = None;
        client.initialize().await;
        restart.cancel();
        service.await.unwrap().unwrap();
    })
    .await
    .unwrap();
}

#[cfg(unix)]
#[tokio::test(flavor = "multi_thread", worker_threads = 2)]
async fn mcp_and_telnet_share_a_pty_and_mcp_shutdown_preserves_the_bridge() {
    use std::io::{Read, Write};

    use bridge_core::{Bridge, BridgeConfig, BridgeState};
    use serialport::{SerialPort, TTYPort};
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    timeout(Duration::from_secs(10), async {
        let (mut master, slave) = TTYPort::pair().unwrap();
        let device = slave.name().unwrap();
        drop(slave);
        master.set_timeout(Duration::from_secs(2)).unwrap();
        let mut bridge = Bridge::start(
            BridgeConfig::new(device.clone(), "127.0.0.1:0".parse().unwrap()),
            &tokio::runtime::Handle::current(),
        );
        let telnet_address = loop {
            match bridge.status().state {
                BridgeState::Running(address) => break address,
                BridgeState::Failed(error) => panic!("{error}"),
                _ => tokio::time::sleep(Duration::from_millis(5)).await,
            }
        };
        let mut telnet = TcpStream::connect(telnet_address).await.unwrap();
        telnet.read_exact(&mut [0; 21]).await.unwrap();

        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let mut client = Client {
            address: listener.local_addr().unwrap(),
            session_header: None,
            next_id: AtomicU64::new(3),
        };
        let bridges = Bridges::default();
        bridges.write().unwrap().push(bridge.connection());
        let cancel = CancellationToken::new();
        let (ready, started) = oneshot::channel();
        let service = tokio::spawn(serve_listener(
            listener,
            Config {
                auth_enabled: true,
                token: TOKEN.into(),
                ..Config::default()
            },
            bridges,
            cancel.clone(),
            ready,
        ));
        started.await.unwrap();
        client.initialize().await;
        let attached = client
            .call("serial_attach", json!({ "port": device }))
            .await;
        let session = attached["session_id"].as_str().unwrap();

        let device_reply = tokio::task::spawn_blocking(move || {
            let mut command = [0; 5];
            master.read_exact(&mut command).unwrap();
            assert_eq!(&command, b"test\r");
            master.write_all(b"ready\r\n").unwrap();
            master
        });
        let result = client
            .call(
                "serial_execute",
                json!({ "session_id": session, "command": "test", "expect": "ready" }),
            )
            .await;
        assert_eq!(result["bytes_written"], 5);
        assert_eq!(result["completion_reason"], "matched");
        assert!(result["exit_code"].is_null());
        let mut master = device_reply.await.unwrap();
        let mut output = [0; 7];
        telnet.read_exact(&mut output).await.unwrap();
        assert_eq!(&output, b"ready\r\n");

        let result = client
            .call(
                "serial_read",
                json!({ "session_id": session, "cursor":result["start_cursor"], "mode": "hex" }),
            )
            .await;
        assert_eq!(result["output"], "72 65 61 64 79 0d 0a");
        let request_id=client.next_id.fetch_add(1,Ordering::Relaxed);
        let waiting=client.post(json!({"jsonrpc":"2.0","method":"tools/call","id":request_id,"params":{"name":"serial_send","arguments":{"session_id":session,"trigger_command":"arm","wait_for":"go!","data":"unexpected"}}}),Some(TOKEN));
        let cancel_request=async {
            let board=tokio::task::spawn_blocking(move ||{
                let mut trigger=[0;4]; master.read_exact(&mut trigger).unwrap();assert_eq!(&trigger,b"arm\r");master
            }).await.unwrap();
            let (status,_,_)=client.post(json!({"jsonrpc":"2.0","method":"notifications/cancelled","params":{"requestId":request_id}}),Some(TOKEN)).await;
            assert_eq!(status,StatusCode::ACCEPTED);
            board
        };
        // The transport may close the cancelled SSE stream without a result.
        // The next physical write must be "wait\r", never the conditional reply.
        let (_,mut master)=tokio::join!(waiting,cancel_request);
        master.write_all(b"go!").unwrap();
        let pending = client.call(
            "serial_execute",
            json!({
                "session_id": session, "command": "wait", "expect": "never", "timeout_ms": 5000
            }),
        );
        let detach = async {
            let board = tokio::task::spawn_blocking(move || {
                let mut command = [0; 5];
                master.read_exact(&mut command).unwrap();
                assert_eq!(&command, b"wait\r");
                master
            })
            .await
            .unwrap();
            assert_eq!(
                client
                    .call(
                        "serial_send",
                        json!({ "session_id": session, "data": "overlap" })
                    )
                    .await["completion_reason"],
                "busy"
            );
            let detached = client
                .call("serial_detach", json!({ "session_id": session }))
                .await;
            assert_eq!(detached["detached"], true);
            board
        };
        let (result, mut master) = tokio::join!(pending, detach);
        assert_eq!(result["completion_reason"], "cancelled");
        assert_eq!(
            client
                .call("serial_detach", json!({ "session_id": session }))
                .await["detached"],
            true
        );
        assert_eq!(
            client
                .call(
                    "serial_send",
                    json!({ "session_id": session, "data": "stale" })
                )
                .await["completion_reason"],
            "invalid_session"
        );

        cancel.cancel();
        service.await.unwrap().unwrap();
        telnet.write_all(b"ok\r\n").await.unwrap();
        tokio::task::spawn_blocking(move || {
            let mut command = [0; 3];
            master.read_exact(&mut command).unwrap();
            assert_eq!(&command, b"ok\r");
        })
        .await
        .unwrap();
        bridge.stop().await.unwrap();
    })
    .await
    .unwrap();
}
