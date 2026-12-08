mod dav;
#[cfg(test)]
mod tests;
mod tools;
pub use dav::Endpoint;

use std::{
    io,
    net::{Ipv4Addr, SocketAddrV4},
    sync::{Arc, RwLock},
    time::Duration,
};

use axum::{
    Router,
    extract::Request,
    http::{HeaderValue, StatusCode, header},
    middleware::{self, Next},
    response::{IntoResponse, Response},
};
use bridge_core::BridgeConnection;
use hyper::server::conn::http1;
use hyper_util::{
    rt::{TokioIo, TokioTimer},
    service::TowerToHyperService,
};
use rmcp::transport::streamable_http_server::{
    StreamableHttpServerConfig, StreamableHttpService, session::local::LocalSessionManager,
};
use serde::{Deserialize, Serialize};
use subtle::ConstantTimeEq;
use tokio::{net::TcpListener, task::JoinSet};
use tokio_util::sync::CancellationToken;

pub type Bridges = Arc<RwLock<Vec<BridgeConnection>>>;

#[derive(Clone, Deserialize, Eq, PartialEq, Serialize)]
pub struct Config {
    pub host: Ipv4Addr,
    pub port: u16,
    pub auth_enabled: bool,
    pub token: String,
    pub auto_start: bool,
    #[serde(default)]
    pub allowed_hosts: Vec<String>,
    #[serde(default)]
    pub webdav: Vec<Endpoint>,
    #[serde(default, skip_serializing)]
    pub state_directory: Option<std::path::PathBuf>,
}

impl Default for Config {
    fn default() -> Self {
        Self {
            host: Ipv4Addr::LOCALHOST,
            port: 8765,
            auth_enabled: false,
            token: String::new(),
            auto_start: false,
            allowed_hosts: Vec::new(),
            webdav: Vec::new(),
            state_directory: None,
        }
    }
}

impl Config {
    pub fn address(&self) -> SocketAddrV4 {
        SocketAddrV4::new(self.host, self.port)
    }

    pub fn url(&self) -> String {
        let host = if self.host.is_unspecified() {
            Ipv4Addr::LOCALHOST
        } else {
            self.host
        };
        format!("http://{host}:{}/mcp", self.port)
    }

    pub fn validate(&self) -> Result<(), &'static str> {
        if self.webdav.len() > 2 {
            return Err("最多配置两个 WebDAV 服务");
        }
        for endpoint in &self.webdav {
            endpoint.validate()?;
        }
        if self.allowed_hosts.iter().any(|s| {
            s.is_empty()
                || !s
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b".-".contains(&b))
        }) {
            return Err("allowed_hosts must contain bare IPv4 addresses or DNS names");
        }
        if self.port == 0 {
            return Err("监听端口必须在 1–65535 之间。");
        }
        if !self.host.is_loopback() && !self.auth_enabled {
            return Err("监听非回环地址时须启用 Token 认证。");
        }
        if self.auth_enabled {
            let token = self.token.trim_end_matches('=');
            if token.is_empty()
                || self.token.len() > 256
                || !token
                    .bytes()
                    .all(|byte| byte.is_ascii_alphanumeric() || b"._~+/-".contains(&byte))
            {
                return Err("请输入有效 Token，或点击生成 Token。");
            }
        }
        Ok(())
    }
}

pub async fn serve(
    config: Config,
    bridges: Bridges,
    cancel: CancellationToken,
    ready: tokio::sync::oneshot::Sender<()>,
) -> io::Result<()> {
    config
        .validate()
        .map_err(|error| io::Error::new(io::ErrorKind::InvalidInput, error))?;
    let listener = TcpListener::bind(config.address()).await?;
    serve_listener(listener, config, bridges, cancel, ready).await
}

async fn serve_listener(
    listener: TcpListener,
    config: Config,
    bridges: Bridges,
    cancel: CancellationToken,
    ready: tokio::sync::oneshot::Sender<()>,
) -> io::Result<()> {
    let dav = dav::Store::new(config.webdav, config.state_directory)?;
    let hub = Arc::new(tools::Hub::new(bridges, cancel.clone(), dav));
    let mut transport = StreamableHttpServerConfig::default()
        .enforce_origin_validation()
        .with_max_request_body_bytes(512 * 1024)
        .with_cancellation_token(cancel.clone());
    if !config.allowed_hosts.is_empty() {
        transport.allowed_hosts.extend(config.allowed_hosts);
    } else if config.host.is_unspecified() {
        // A wildcard listener uses strong bearer authentication and rejects browser origins.
        transport = transport.disable_allowed_hosts();
    } else {
        transport.allowed_hosts.push(config.host.to_string());
    }
    let service: StreamableHttpService<tools::SerialTools, LocalSessionManager> =
        StreamableHttpService::new(
            {
                let hub = Arc::clone(&hub);
                move || Ok(tools::SerialTools::new(Arc::clone(&hub)))
            },
            Default::default(),
            transport,
        );
    let mut routes = Router::new().route_service("/mcp", service);
    if config.auth_enabled {
        let expected: HeaderValue = format!("Bearer {}", config.token)
            .parse()
            .expect("validated token");
        routes = routes.layer(middleware::from_fn(move |request: Request, next: Next| {
            let expected = expected.clone();
            async move { authorize(&expected, request, next).await }
        }));
    }
    let _ = ready.send(());

    let mut connections = JoinSet::new();
    let result = loop {
        tokio::select! {
            biased;
            () = cancel.cancelled() => break Ok(()),
            _ = connections.join_next(), if !connections.is_empty() => (),
            connection = listener.accept(), if connections.len() < 128 => {
                let (socket, _) = match connection {
                    Ok(connection) => connection,
                    Err(error) => break Err(error),
                };
                let service = TowerToHyperService::new(routes.clone());
                connections.spawn(async move {
                    let _ = http1::Builder::new()
                        .timer(TokioTimer::new())
                        .header_read_timeout(Duration::from_secs(10))
                        .serve_connection(TokioIo::new(socket), service)
                        .await;
                });
            }
        }
    };
    drop(listener);
    cancel.cancel();
    connections.shutdown().await;
    hub.close().await;
    result
}

async fn authorize(expected: &HeaderValue, request: Request, next: Next) -> Response {
    let mut headers = request.headers().get_all(header::AUTHORIZATION).iter();
    if let Some(value) = headers.next()
        && headers.next().is_none()
        && bool::from(value.as_bytes().ct_eq(expected.as_bytes()))
    {
        return next.run(request).await;
    }
    (
        StatusCode::UNAUTHORIZED,
        [(header::WWW_AUTHENTICATE, "Bearer")],
    )
        .into_response()
}
