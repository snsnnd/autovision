#![windows_subsystem = "windows"]

use serde::Deserialize;
use std::{
    io::{self, BufRead, BufReader, Write},
    os::windows::process::CommandExt,
    path::PathBuf,
    process::{Child, Command, Stdio},
    sync::{mpsc, Mutex},
    thread,
    time::{Duration, Instant},
};
use tauri::{
    menu::MenuBuilder,
    tray::{MouseButton, TrayIconBuilder, TrayIconEvent},
    AppHandle, Manager, RunEvent, WebviewUrl, WebviewWindowBuilder, WindowEvent,
};

#[derive(Deserialize)]
struct Ready {
    port: u16,
    initialized: bool,
    preferences: PathBuf,
}

#[derive(Deserialize)]
struct Preferences {
    render_mode: String,
    release_seconds: u64,
}

struct Shell {
    ready: Ready,
    bridge: Mutex<Bridge>,
    size: Mutex<(f64, f64)>,
}

impl Shell {
    fn preferences(&self) -> Preferences {
        std::fs::read(&self.ready.preferences)
            .ok()
            .and_then(|bytes| serde_json::from_slice(&bytes).ok())
            .unwrap_or(Preferences {
                render_mode: "auto".into(),
                release_seconds: 30,
            })
    }
}

struct Bridge(Child);

impl Drop for Bridge {
    fn drop(&mut self) {
        // EOF also stops the sidecar if the window process is terminated.
        drop(self.0.stdin.take());
        for _ in 0..40 {
            if let Ok(Some(_)) = self.0.try_wait() {
                return;
            }
            thread::sleep(Duration::from_millis(50));
        }
        let _ = self.0.kill();
        let _ = self.0.wait();
    }
}

fn start_bridge() -> io::Result<(Bridge, Ready)> {
    let exe = std::env::current_exe()?.with_file_name("vision-bridge.exe");
    let mut bridge = Bridge(
        Command::new(exe)
            .creation_flags(0x08000000) // CREATE_NO_WINDOW
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .spawn()?,
    );
    let pipe = bridge.0.stdout.take().unwrap();
    let (tx, rx) = mpsc::channel();
    thread::spawn(move || {
        let mut reader = BufReader::new(pipe);
        let mut line = String::new();
        if reader.read_line(&mut line).is_ok() {
            let _ = tx.send(line);
        }
        let _ = io::copy(&mut reader, &mut io::sink());
    });
    let line = rx
        .recv_timeout(Duration::from_secs(30))
        .map_err(|_| io::Error::other("Python Bridge startup timed out"))?;
    Ok((bridge, serde_json::from_str(&line)?))
}

fn show(app: &AppHandle, page: &str) -> tauri::Result<()> {
    if let Some(win) = app.get_webview_window("main") {
        win.unminimize()?;
        win.show()?;
        win.set_focus()?;
        win.eval("window.edgeMinimized = false; window.dispatchEvent(new Event('edge-visibility')); window.dispatchEvent(new Event('edge-restored'))")?;
        if !page.is_empty() {
            win.eval(format!("location.hash = '{page}'"))?;
        }
        return Ok(());
    }
    let Some(shell) = app.try_state::<Shell>() else {
        return Ok(());
    };
    let port = shell.ready.port;
    let url = format!("http://127.0.0.1:{port}/#{page}").parse().unwrap();
    let (width, height) = *shell.size.lock().unwrap();
    let handle = app.clone();
    let mut builder = WebviewWindowBuilder::new(app, "main", WebviewUrl::External(url))
        .title("AutoVision Edge V7 · 产线看护终端")
        .inner_size(width, height)
        .min_inner_size(820.0, 500.0)
        .center()
        .initialization_script("window.edgeTrayAvailable = true;")
        .on_navigation(move |url| {
            let local = url.scheme() == "http"
                && url.host_str() == Some("127.0.0.1")
                && url.port() == Some(port);
            // Only the loopback UI can request this transition. Cancel the
            // navigation so a hidden settings form retains unsaved input.
            if local && url.path() == "/__edge_idle" {
                let preserve = url.query() == Some("preserve");
                let app = handle.clone();
                let _ = handle.run_on_main_thread(move || {
                    if let Some(win) = app.get_webview_window("main") {
                        if preserve {
                            if win.hide().is_ok() {
                                // WebView2 can still report visible after a native hide.
                                let _ = win.eval("window.edgeMinimized = true; window.dispatchEvent(new Event('edge-visibility'))");
                            }
                        } else {
                            let _ = win.destroy();
                        }
                    }
                });
                return false;
            }
            local
        });
    let prefs = shell.preferences();
    let flags = match prefs.render_mode.as_str() {
        "software" => "--disable-gpu",
        "hardware" => "--use-angle=d3d11",
        _ => "",
    };
    if !flags.is_empty() {
        builder = builder
            .data_directory(app.path().app_local_data_dir()?.join(&prefs.render_mode))
            .additional_browser_args(flags);
    }
    builder.build()?;
    Ok(())
}

fn install_tray(app: &AppHandle) -> tauri::Result<()> {
    let menu = MenuBuilder::new(app)
        .text("open", "打开控制台")
        .text("agent", "代理与任务")
        .text("settings", "本机设置")
        .separator()
        .text("pause", "暂停 Runner 接单")
        .separator()
        .text("quit", "退出客户端")
        .build()?;
    TrayIconBuilder::new()
        .icon(app.default_window_icon().unwrap().clone())
        .tooltip("AutoVision Edge V7 · 双击打开控制台")
        .menu(&menu)
        .show_menu_on_left_click(false)
        .on_tray_icon_event(|tray, event| {
            if matches!(
                event,
                TrayIconEvent::DoubleClick {
                    button: MouseButton::Left,
                    ..
                }
            ) {
                let _ = show(tray.app_handle(), "");
            }
        })
        .on_menu_event(|app, event| match event.id.as_ref() {
            "quit" => app.exit(0),
            "pause" => {
                let state = app.state::<Shell>();
                let mut child = state.bridge.lock().unwrap();
                if let Some(stdin) = &mut child.0.stdin {
                    let _ = stdin.write_all(b"pause\n");
                }
            }
            "open" => {
                let _ = show(app, "");
            }
            "agent" | "settings" => {
                let _ = show(app, event.id.as_ref());
            }
            _ => {}
        })
        .build(app)?;
    Ok(())
}

// WebView2 can still report document.visibilityState=visible when minimized.
// Check the native window and never hold a WebView handle across sleeps.
fn watch_minimize(app: AppHandle) {
    let mut deadline = None;
    loop {
        thread::sleep(Duration::from_secs(1));
        let Some(win) = app.get_webview_window("main") else {
            deadline = None;
            continue;
        };
        let minimized = win.is_minimized().unwrap_or(false);
        if minimized != deadline.is_some() {
            let _ = win.eval(format!(
                "window.edgeMinimized = {minimized}; window.dispatchEvent(new Event('edge-visibility'))"
            ));
        }
        if !minimized {
            deadline = None;
            continue;
        }
        let due = deadline.get_or_insert_with(|| {
            let delay = app.state::<Shell>().preferences().release_seconds;
            (delay > 0).then(|| Instant::now() + Duration::from_secs(delay.min(3600)))
        });
        if due.is_some_and(|t| Instant::now() >= t) {
            let _ = win.clone().run_on_main_thread(move || {
                if win.is_minimized().unwrap_or(false) {
                    let _ = win.destroy();
                }
            });
        }
    }
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, args, _| {
            if !args.iter().any(|a| a == "--background") {
                let _ = show(app, "");
            }
        }))
        .setup(|app| {
            let (bridge, ready) = start_bridge()?;
            let silent = ready.initialized && std::env::args().any(|a| a == "--background");
            app.manage(Shell {
                ready,
                bridge: Mutex::new(bridge),
                size: Mutex::new((1380.0, 860.0)),
            });
            install_tray(app.handle())?;
            if !silent {
                show(app.handle(), "")?;
            }
            let handle = app.handle().clone();
            thread::spawn(move || watch_minimize(handle));
            Ok(())
        })
        .on_window_event(|window, event| {
            if let WindowEvent::Resized(size) = event {
                if size.width > 0 && size.height > 0 && !window.is_maximized().unwrap_or(false) {
                    let logical = size.to_logical::<f64>(window.scale_factor().unwrap_or(1.0));
                    *window.state::<Shell>().size.lock().unwrap() = (logical.width, logical.height);
                }
            }
        })
        .build(tauri::generate_context!())?;
    app.run(|_, event| {
        if let RunEvent::ExitRequested {
            code: None, api, ..
        } = event
        {
            api.prevent_exit();
        }
    });
    Ok(())
}
