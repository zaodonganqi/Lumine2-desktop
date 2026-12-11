//! The unattended UI check behind `--verify-ui`: drives the real window through every screen of
//! the panel and writes PNG captures next to the report file. It runs on the window thread and
//! pumps messages while it waits, so it only starts before the event loop does.

use std::{
    cell::RefCell,
    io::{BufRead, BufReader, Read},
    os::windows::process::CommandExt,
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::mpsc,
    time::{Duration, Instant},
};

use windows::Win32::System::Threading::CREATE_NO_WINDOW;

use crate::{bridge, overlay, text, update, win, Failure, Result};

thread_local! {
    /// How the first page load ended. `None` while it is still on its way.
    static NAVIGATED: RefCell<Option<Result<()>>> = const { RefCell::new(None) };
}

/// Called by the WebView2 `NavigationCompleted` handler on the window thread.
pub fn navigated(result: Result<()>) {
    NAVIGATED.with(|navigated| *navigated.borrow_mut() = Some(result));
}

/// Runs the check and closes the window, whatever came out.
pub fn run(app: &tauri::AppHandle) {
    if let Err(error) = check(app) {
        // FailVerification: Report(error); Environment.ExitCode = 1; Close();
        let data = crate::lock(app).data.clone();
        win::report(&data, &error);
        crate::lock(app).exit_code = 1;
    }
    crate::close_now(app);
}

fn check(app: &tauri::AppHandle) -> Result<()> {
    let (root, data, verification, handle, window, page) = {
        let state = crate::lock(app);
        (
            state.root.clone(),
            state.data.clone(),
            state.verification.clone().unwrap_or_default(),
            state.handle,
            state.window.clone(),
            state.page.clone(),
        )
    };
    let (window, page) = (window.ok_or_else(|| gone())?, page.ok_or_else(|| gone())?);
    let mut check = Check { app: app.clone(), window, page, root, data, verification, handle };

    // The C# host began in its NavigationCompleted handler; here the handler only records the end.
    let deadline = Instant::now() + Duration::from_secs(60);
    let navigated = loop {
        let navigated = NAVIGATED.with(|navigated| navigated.borrow().clone());
        if navigated.is_some() || Instant::now() > deadline {
            break navigated;
        }
        win::delay(Duration::from_millis(50)).then_some(()).ok_or_else(Failure::cancelled)?;
    };
    match navigated {
        Some(Ok(())) => {}
        Some(Err(error)) => return Err(Failure::invalid(error.message())),
        None => return Err(Failure::timeout("WebView2 did not reach the setup screen.")),
    }

    let text = check.panel_pages()?;
    // `File.WriteAllText(verification, text, Encoding.UTF8)`: a UTF-8 file with its byte order mark.
    std::fs::write(&check.verification, [b"\xEF\xBB\xBF".as_slice(), text.as_bytes()].concat())?;
    Ok(())
}

fn gone() -> Failure {
    Failure::new("Tauri.Error", "The main window is gone.")
}

struct Check {
    app: tauri::AppHandle,
    window: tauri::Window,
    page: tauri::Webview,
    root: PathBuf,
    data: PathBuf,
    verification: PathBuf,
    handle: win::Window,
}

/// A JSON string literal, the way the C# host embedded text in its scripts.
fn literal(text: &str) -> String {
    serde_json::to_string(text).expect("serialisable")
}

impl Check {
    /// A script's JSON-encoded result, such as `"true"` or `null`.
    fn script(&self, javascript: &str) -> Result<String> {
        crate::script::execute(&self.page, javascript.to_string())
    }

    fn run(&self, javascript: impl Into<String>) -> Result<()> {
        self.script(&javascript.into())?;
        Ok(())
    }

    /// `WaitForWebCondition`: polls an expression for three seconds.
    fn wait_for(&self, expression: &str) -> Result<()> {
        for _ in 0..25 {
            if self.script(expression)? == "true" {
                return Ok(());
            }
            self.pause(120)?;
        }
        Err(Failure::timeout(format!("WebView2 验收未达到预期界面状态：{expression}")))
    }

    fn pause(&self, millis: u64) -> Result<()> {
        win::delay(Duration::from_millis(millis)).then_some(()).ok_or_else(Failure::cancelled)
    }

    /// `ClickWebButton`: the first element of `selector` with exactly this text.
    fn click(&self, label: &str, selector: &str) -> Result<()> {
        self.run(format!(
            "Array.from(document.querySelectorAll({})).find(x => x.textContent.trim() === {}).click()",
            literal(selector),
            literal(label)
        ))
    }

    /// A DevTools Protocol command, for keystrokes the page must receive as real input.
    fn key(&self, parameters: &str) -> Result<()> {
        crate::script::devtools(&self.page, "Input.dispatchKeyEvent", parameters)
    }

    /// `CaptureView`: `<report><suffix>.png`.
    fn capture(&self, suffix: &str) -> Result<()> {
        crate::script::capture(&self.page, &self.frame(suffix))
    }

    /// The capture path for `suffix`, shared with the overlay's captures.
    fn frame(&self, suffix: &str) -> PathBuf {
        let stem = self.verification.file_stem().unwrap_or_default().to_string_lossy();
        self.folder().join(format!("{stem}{suffix}.png"))
    }

    /// The client size in CSS pixels, as `ClientSize` was.
    fn size(&self) -> Result<(f64, f64)> {
        let scale = self.window.scale_factor()?;
        let size = self.window.inner_size()?;
        Ok((size.width as f64 / scale, size.height as f64 / scale))
    }

    /// `ClientSize = new Size(...)`. The page is sized here as well: a webview only follows its window from
    /// inside the event loop, and that starts after this check.
    fn resize(&self, width: f64, height: f64) -> Result<()> {
        self.window.set_size(tauri::LogicalSize::new(width, height))?;
        Ok(self.page.set_size(self.window.inner_size()?)?)
    }

    fn folder(&self) -> PathBuf {
        self.verification.parent().map(|folder| folder.to_path_buf()).unwrap_or_default()
    }

    /// The prepared data folder that the deeper fixture checks need, `native-ui-data` beside the report.
    fn fixture_data(&self) -> PathBuf {
        self.folder().join("native-ui-data")
    }

    /// Whether the check runs against that folder with `switch` turned on.
    fn fixture(&self, switch: &str) -> bool {
        let expected = self.fixture_data();
        std::env::var_os(switch).is_some_and(|value| value == "1")
            && self.data.to_string_lossy().to_uppercase() == expected.to_string_lossy().to_uppercase()
    }
}

impl Check {
    /// The main sequence: the setup screen, its dialogs, the play tab, and the overlay.
    fn panel_pages(&mut self) -> Result<String> {
        // Every visible primary button has its liquid-fill layer stretched over the whole button.
        const PRIMARY_FILL_READY: &str = r##"(() => {
            const buttons = Array.from(document.querySelectorAll('button.primary-action'))
                .filter(button => button.offsetWidth > 0);
            return buttons.length > 0 && buttons.every(button => {
                const layer = button.querySelector(':scope > .liquid-fill');
                const svg = layer?.querySelector('svg');
                if (!svg) return false;
                const bounds = layer.getBoundingClientRect();
                const pigment = svg.getBoundingClientRect();
                return pigment.width >= bounds.width - 0.5 && pigment.height >= bounds.height - 0.5;
            });
        })()"##;
        // The credit line sits at the bottom-left, under the page, and links to the author.
        const CREDIT_READY: &str = r##"(() => {
            const credit = document.querySelector('.workspace-credit');
            const link = credit?.querySelector('a');
            const page = document.querySelector('.workspace-page');
            if (!credit || !link || !page) return false;
            const bounds = credit.getBoundingClientRect();
            return credit.textContent.trim() === 'made by 躁动的氨气'
                && link.textContent.trim() === '躁动的氨气'
                && link.href === 'https://github.com/zaodonganqi'
                && link.target === '_blank'
                && getComputedStyle(link).textDecorationLine.includes('underline')
                && link.getBoundingClientRect().left < 120
                && Math.abs(bounds.bottom - window.innerHeight) < 2
                && page.getBoundingClientRect().bottom <= bounds.top + 1;
        })()"##;

        // Up to 42 seconds for the panel to report a ready environment.
        for _ in 0..120 {
            let json = self.script("document.body.textContent")?;
            let text: Option<String> = serde_json::from_str(&json)?;
            let text = text.unwrap_or_default();
            let online_first_run = text.contains("首次使用需下载推理环境") || text.contains("推理环境待下载");
            if !text.contains("一键启动") || !(text.contains("内置运行环境正常") || online_first_run) {
                self.pause(350)?;
                continue;
            }
            let enabled = "Array.from(document.querySelectorAll('button')).some(x => x.textContent.trim() === '一键启动' && !x.disabled)";
            if online_first_run && self.script(enabled)? != "true" {
                self.pause(350)?;
                continue;
            }

            // No theme switch: the panel is light only, like the title bar.
            self.wait_for("!document.querySelector('.app-theme-switch') && !document.documentElement.hasAttribute('data-theme') && getComputedStyle(document.documentElement).colorScheme.includes('light')")?;
            self.wait_for(&format!(
                "document.title === {} && document.querySelector('.brand img')?.naturalWidth > 0 && document.querySelector('.brand-version')?.textContent === {}",
                literal(text::BRAND),
                literal(&format!("v{}", update::Version::current()))
            ))?;
            self.wait_for(CREDIT_READY)?;
            self.wait_for("document.activeElement === document.querySelector('.workspace')")?;

            // Tab must land on the first header tab with a visible focus ring, and nothing else.
            self.key(r#"{"type":"rawKeyDown","key":"Tab","code":"Tab","windowsVirtualKeyCode":9}"#)?;
            self.key(r#"{"type":"keyUp","key":"Tab","code":"Tab","windowsVirtualKeyCode":9}"#)?;
            let chrome = self.script(
                r##"(() => {
                    const workspace = document.querySelector('.workspace');
                    const tab = workspace.querySelector('.workspace-header [data-tab-id=setup]');
                    tab.focus({ preventScroll: true });
                    const tabFocused = document.activeElement === tab;
                    const tabFocusVisible = tab.matches(':focus-visible');
                    const tabStyle = getComputedStyle(tab);
                    const badge = workspace.querySelector('.badge');
                    return {
                        tabFocused, tabFocusVisible,
                        tabOutline: tabStyle.outlineStyle,
                        tabDecoration: tabStyle.textDecorationLine,
                        badgeRadius: badge && getComputedStyle(badge).borderRadius,
                        badgeDot: badge && getComputedStyle(badge, '::before').content,
                    };
                })()"##,
            )?;
            let appearance: serde_json::Value = serde_json::from_str(&chrome)?;
            let expected = [
                ("tabFocused", serde_json::json!(true)),
                ("tabFocusVisible", serde_json::json!(true)),
                ("tabOutline", serde_json::json!("none")),
                ("tabDecoration", serde_json::json!("none")),
                ("badgeRadius", serde_json::json!("99px")),
                ("badgeDot", serde_json::json!("\"\"")),
            ];
            if expected.iter().any(|(field, value)| appearance[*field] != *value) {
                return Err(Failure::invalid(format!("顶部焦点或状态徽标样式异常：{chrome}")));
            }
            self.wait_for("getComputedStyle(document.activeElement).boxShadow.includes('inset')")?;
            self.capture("-tab-focus")?;
            self.run("document.querySelector('.workspace').focus({ preventScroll: true })")?;
            self.wait_for(PRIMARY_FILL_READY)?;
            self.capture("")?;

            // The primary action's blur follows the pointer.
            let cta = "document.querySelector('main .primary-action:not(:disabled)')";
            self.run(format!("{cta}.dispatchEvent(new PointerEvent('pointerenter', {{ pointerType: 'mouse' }}))"))?;
            self.wait_for(&format!("{cta}.querySelector('feGaussianBlur').getAttribute('stdDeviation') === '3'"))?;
            self.capture("-primary-hover")?;
            self.run(format!("{cta}.dispatchEvent(new PointerEvent('pointerleave', {{ pointerType: 'mouse' }}))"))?;
            self.wait_for(&format!("{cta}.querySelector('feGaussianBlur').getAttribute('stdDeviation') === '12'"))?;

            self.open_settings()?;
            self.wait_for("document.querySelector('.settings-dialog .update-settings .settings-row button:not(:disabled)')?.textContent.trim() === '检查更新'")?;
            self.wait_for(PRIMARY_FILL_READY)?;
            self.pause(360)?;
            self.capture("-settings")?;
            self.model_settings()?;
            self.close_settings()?;

            if online_first_run {
                self.click("一键启动", "button")?;
                self.wait_for("document.querySelector('.sd-dialog-layer[data-visible=true] [role=dialog]')?.innerText.includes('准备首次运行') === true")?;
                self.pause(360)?;
                self.capture("-prepare")?;
                self.click("取消", ".sd-dialog-layer[data-visible=true] button")?;
                self.wait_for("!document.querySelector('.sd-dialog-layer[data-visible=true]')")?;
            }
            self.click("导入模型", "button")?;
            self.wait_for("document.querySelector('.sd-dialog-layer[data-visible=true] [role=dialog]') !== null")?;
            self.pause(360)?;
            self.capture("-dialog")?;
            self.click("取消", ".sd-dialog-layer[data-visible=true] button")?;
            self.wait_for("!document.querySelector('.sd-dialog-layer[data-visible=true]')")?;
            self.log_dialog("环境日志", "-environment-log")?;

            self.click("游戏控制", "button")?;
            // Both log buttons sit on the same row as the first action of their card.
            self.wait_for(
                r##"(() => {
                    function aligned(id, label) {
                        const actions = document.getElementById(id)?.closest('section').querySelector('form .actions');
                        if (!actions) return false;
                        const button = Array.from(actions.querySelectorAll('button')).find(x => x.textContent.trim() === label);
                        return !!button && Math.abs(button.getBoundingClientRect().top - actions.firstElementChild.getBoundingClientRect().top) <= 1;
                    }
                    return aligned('game-title', '客户端日志') && aligned('server-title', '模型服务日志');
                })()"##,
            )?;
            self.card_badge("game-title", Some("待开始"))?;
            self.card_badge("server-title", Some("未启动"))?;
            self.pause(360)?;
            self.capture("-play-wide")?;
            self.model_action()?;

            self.click("环境与模型", "button")?;
            self.resize(690., 750.)?;
            self.pause(420)?;
            self.capture("-setup-narrow")?;
            self.run_modes()?;

            self.click("游戏控制", "button")?;
            self.wait_for("document.querySelector('[data-ui=select-trigger]') !== null")?;
            // Port and address fields line up in one row.
            self.wait_for(
                r##"(() => {
                    const field = label => Array.from(document.querySelectorAll('label.field'))
                        .find(row => row.firstElementChild?.textContent === label)?.querySelector('input');
                    const port = field('监听端口');
                    const address = field('监听地址');
                    if (!port || !address?.readOnly || !address.value) return false;
                    const a = port.getBoundingClientRect(), b = address.getBoundingClientRect();
                    return Math.abs(a.top - b.top) <= 1 && Math.abs(a.height - b.height) <= 1 &&
                        Math.abs(a.width - b.width) <= 1;
                })()"##,
            )?;
            self.pause(420)?;
            self.wait_for(CREDIT_READY)?;
            self.capture("-play-narrow")?;
            self.run("document.querySelector('[data-ui=select-trigger]').click()")?;
            self.wait_for("document.querySelector('[data-ui=select-trigger][aria-expanded=true]') !== null")?;
            self.pause(360)?;
            self.capture("-select")?;
            self.run(
                "document.querySelector('[data-ui=select-trigger]').click(); \
                 const page = document.querySelector('.workspace-page'); page.scrollTop = page.scrollHeight;",
            )?;
            self.wait_for("(() => { const page = document.querySelector('.workspace-page'); return page.scrollTop > 0 || page.scrollHeight <= page.clientHeight; })()")?;
            self.wait_for(CREDIT_READY)?;
            self.pause(360)?;
            self.capture("-play-scroll")?;
            self.log_dialog("客户端日志", "-client-log")?;
            self.log_dialog("模型服务日志", "-server-log")?;
            self.overlay()?;
            return Ok(text);
        }
        Err(Failure::timeout("WebView2 did not reach the setup screen."))
    }

    fn open_settings(&self) -> Result<()> {
        self.click("设置", "button")?;
        // Titles and controls share a row; both tab groups and the button end flush on the right.
        self.wait_for(
            r##"(() => {
                const dialog = document.querySelector('.sd-dialog-layer[data-visible=true] .settings-dialog');
                const mode = dialog?.querySelector('.run-mode');
                const tabs = mode?.querySelector('.sd-tabs');
                const modeTitle = mode?.querySelector('h2');
                const updateSummary = dialog?.querySelector('.update-summary');
                const updateTitle = updateSummary?.querySelector('h2');
                const currentVersion = updateSummary?.querySelector('p');
                const updateButton = dialog?.querySelector('.update-settings .settings-row button');
                if (!tabs || !modeTitle || !updateTitle || !currentVersion || !updateButton || dialog.querySelector('.sd-dialog-foot')) return false;
                if (document.querySelector('.workspace-page .run-mode') || tabs.querySelectorAll('button').length !== 3 ||
                    !tabs.querySelector('.sd-tabs-pill[data-ready=true]')) return false;
                function inSameRow(title, control) {
                    const a = title.getBoundingClientRect(), b = control.getBoundingClientRect();
                    return b.left > a.right && Math.abs(a.top + a.height / 2 - b.top - b.height / 2) <= 1;
                }
                const tabsRight = tabs.getBoundingClientRect().right;
                const body = dialog.querySelector('.sd-dialog-body');
                return modeTitle.textContent === '运行模式' && updateTitle.textContent === '软件更新' &&
                    currentVersion.getBoundingClientRect().top >= updateTitle.getBoundingClientRect().bottom &&
                    inSameRow(modeTitle, tabs) && inSameRow(updateSummary, updateButton) &&
                    Math.abs(tabsRight - updateButton.getBoundingClientRect().right) <= 1 &&
                    Math.abs(tabsRight - mode.getBoundingClientRect().right) <= 1 && body.scrollWidth <= body.clientWidth;
            })()"##,
        )
    }

    fn close_settings(&self) -> Result<()> {
        self.run("document.querySelector('.sd-dialog-layer[data-visible=true] .settings-dialog .sd-dialog-head button').click()")?;
        self.wait_for("!document.querySelector('.settings-dialog')")
    }

    /// The model start/stop button keeps its DOM node and swaps type and text; the page is fed
    /// canned server answers so no real model is started.
    fn model_action(&self) -> Result<()> {
        let buttons = "[aria-labelledby=server-title] form .actions button";
        let action = format!("document.querySelector('{buttons}')");
        let idle = format!("{action}?.textContent === '启动模型' && {action}.type === 'submit' && !{action}.disabled");
        let active = format!("{action}?.textContent === '停止模型' && {action}.type === 'button' && !{action}.disabled");
        self.run(
            r##"(() => {
                const original = window.fetch;
                const sample = window.modelActionSample = { phase: 'stopped', calls: [] };
                sample.restore = () => { window.fetch = original; delete window.modelActionSample; };
                const json = value => new Response(JSON.stringify(value), { headers: { 'Content-Type': 'application/json' } });
                window.fetch = async (path, options) => {
                    if (options?.method === 'POST' && path.startsWith('/api/server/')) {
                        sample.calls.push(path);
                        if (path === '/api/server/start') sample.phase = 'loading';
                        else if (path === '/api/server/stop') sample.phase = 'stopped';
                        return json({ ok: true });
                    }
                    const response = await original.call(window, path, options);
                    if (!response.ok || (path !== '/api/state' && path !== '/api/setup')) return response;
                    const next = await response.json();
                    if (path === '/api/state') {
                        next.server.state = sample.phase;
                        next.server.pid = sample.phase === 'stopped' ? null : 1;
                    } else {
                        if (next.runtime) next.runtime.state = 'ready';
                        next.model.state = 'ok';
                    }
                    return json(next);
                };
            })()"##,
        )?;
        self.wait_for(&format!("{idle} && document.querySelectorAll('{buttons}').length === 3"))?;
        self.run(format!("window.modelActionSample.button = {action}"))?;
        self.capture("-model-start")?;
        self.click("启动模型", buttons)?;
        self.wait_for(&format!("{active} && {action} === window.modelActionSample.button"))?;
        self.card_badge("server-title", Some("加载中"))?;
        self.click("停止模型", buttons)?;
        self.wait_for(&idle)?;
        self.click("启动模型", buttons)?;
        self.wait_for(&active)?;
        self.run("window.modelActionSample.phase = 'ready'")?;
        self.card_badge("server-title", Some("就绪"))?;
        self.capture("-model-stop")?;
        self.click("停止模型", buttons)?;
        self.wait_for(&format!(
            "{idle} && window.modelActionSample.calls.join(',') === '/api/server/start,/api/server/stop,/api/server/start,/api/server/stop'"
        ))?;
        self.run("window.modelActionSample.restore()")
    }

    /// Local, server and client mode each show their own card, dialogs and badge states.
    fn run_modes(&self) -> Result<()> {
        let modes = ".settings-dialog .run-mode .sd-tabs button";
        let active = ".settings-dialog .run-mode [data-tab-active=true]";
        let selected = format!("document.querySelector('{active}')?.dataset.tabId");
        let tabs = ".workspace-header .sd-tabs button";
        self.open_settings()?;
        self.wait_for(&format!(
            "{selected} === 'local' && Number(getComputedStyle(document.querySelector('main > .motion-switch')).opacity) === 1"
        ))?;
        self.pause(360)?;
        self.capture("-settings-narrow")?;
        self.settings_update_progress()?;

        // Watch that the mode switch never blanks or disables while the mode changes.
        self.run(
            r##"(() => {
                const group = document.querySelector('.settings-dialog .run-mode');
                const panel = document.querySelector('main > .motion-switch');
                const indicator = group.querySelector('.sd-tabs-pill');
                const start = indicator.style.left;
                let flashed = false;
                const observer = new MutationObserver(() => {
                    if (group.disabled || Number(getComputedStyle(panel).opacity) < 0.95) flashed = true;
                });
                observer.observe(group, { attributes: true, attributeFilter: ['disabled'] });
                observer.observe(panel, { attributes: true, attributeFilter: ['style'] });
                window.modeSwitchStayedVisible = () => {
                    observer.disconnect();
                    return !flashed && indicator.style.left !== start;
                };
            })()"##,
        )?;
        self.click("服务端", modes)?;
        self.wait_for(&format!("{selected} === 'server'"))?;
        self.wait_for("window.modeSwitchStayedVisible()")?;
        self.close_settings()?;
        self.click("模型服务", tabs)?;
        self.wait_for(
            "document.getElementById('server-title') !== null && !document.getElementById('game-title') && \
             Array.from(document.querySelectorAll('.field')).some(x => x.innerText.includes('监听端口'))",
        )?;
        self.card_badge("server-title", Some("未启动"))?;
        self.pause(360)?;
        self.capture("-server-mode")?;
        self.server_connection_dialog()?;
        self.log_dialog("模型服务日志", "-lan-server-log")?;

        self.open_settings()?;
        self.wait_for(&format!("{selected} === 'server'"))?;
        self.click("客户端", modes)?;
        self.wait_for(&format!("{selected} === 'client'"))?;
        self.close_settings()?;
        self.wait_for(
            "document.getElementById('game-title') !== null && !document.getElementById('server-title') && \
             !document.querySelector('.sd-field[placeholder=\"192.168.1.20\"]') && \
             document.querySelector('.overlay-option .app-checkbox input') !== null",
        )?;
        self.card_badge("game-title", None)?;
        self.wait_for("(() => { const box = document.querySelector('.overlay-option .app-checkbox input'); return box && !box.disabled && !box.checked; })()")?;
        self.run("document.querySelector('.overlay-option .app-checkbox input').click()")?;
        self.wait_for("document.querySelector('.overlay-option .app-checkbox input')?.checked === true")?;
        self.run("document.querySelector('.overlay-option .app-checkbox input').click()")?;
        self.pause(360)?;
        self.capture("-client-mode")?;
        self.client_connection_dialog()?;
        self.client_connection_badges()?;
        self.log_dialog("客户端日志", "-lan-client-log")?;

        self.click("环境与模型", tabs)?;
        self.wait_for("document.querySelector('main h1')?.textContent === '准备客户端'")?;
        self.log_dialog("环境日志", "-client-environment-log")?;
        self.open_settings()?;
        self.wait_for(&format!("{selected} === 'client'"))?;
        self.click("本机一体", modes)?;
        self.wait_for(&format!("{selected} === 'local'"))?;
        self.close_settings()?;
        self.wait_for("document.querySelector('main h1')?.textContent === '环境与模型' && !document.querySelector('.run-mode')")
    }

    fn server_connection_dialog(&self) -> Result<()> {
        let modal = ".sd-dialog-layer[data-visible=true] .connection-dialog";
        self.click("监听设置", "[aria-labelledby=server-title] button")?;
        self.wait_for(&format!(
            r#"(() => {{
                const modal = document.querySelector('{modal}');
                return modal?.querySelector('h2')?.textContent === '服务端配置' &&
                    Array.from(modal.querySelectorAll('.connection-fields input')).map(x => x.getAttribute('aria-label')).join(',') ===
                    '设备名称,监听地址,服务端口,P2P 端口';
            }})()"#
        ))?;
        self.pause(360)?;
        self.capture("-server-connection")?;
        self.run(format!("document.querySelector('{modal} .sd-dialog-head button').click()"))?;
        self.wait_for("!document.querySelector('.connection-dialog')")
    }

    /// The device list is fed two found servers, then must stop polling until refreshed.
    fn client_connection_dialog(&self) -> Result<()> {
        let modal = ".sd-dialog-layer[data-visible=true] .connection-dialog";
        let list = format!("{modal} .connection-device-list");
        let chosen = format!("{list} input[value=bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb]");
        let discovered = format!("document.querySelectorAll('{list} input').length === 2");
        self.run(
            r##"(() => {
                const original = window.fetch;
                const devices = [
                    { id: 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', name: '工作站', host: '192.0.2.10', port: 8000, links: ['quic', 'tcp'] },
                    { id: 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb', name: '备用主机', host: '192.0.2.11', port: 8100, links: [] },
                ];
                const reply = (devices, searching) => Promise.resolve(new Response(JSON.stringify({ ok: true, devices, searching }),
                    { headers: { 'Content-Type': 'application/json' } }));
                let reads = 0;
                let refreshed = false;
                window.lanDeviceReads = () => reads;
                window.restoreLanDiscoverySamples = () => {
                    window.fetch = original;
                    delete window.lanDeviceReads;
                    delete window.restoreLanDiscoverySamples;
                };
                window.fetch = (path, options) => {
                    if (path === '/api/lan/refresh') {
                        refreshed = true;
                        return reply(devices, true);
                    }
                    if (path === '/api/lan/devices') {
                        reads++;
                        return reply(refreshed ? [{ ...devices[0], name: '工作站（已刷新）' }, devices[1]] : devices, false);
                    }
                    return original.call(window, path, options);
                };
            })()"##,
        )?;
        self.click("连接设置", "[aria-labelledby=game-title] button")?;
        self.wait_for(&discovered)?;
        self.pause(1200)?;
        if self.script("window.lanDeviceReads() === 1")? != "true" {
            return Err(Failure::invalid("设备列表停止扫描后仍在轮询。"));
        }
        self.click("刷新", &format!("{modal} .connection-devices button"))?;
        self.wait_for(&format!("document.querySelector('{list}')?.innerText.includes('工作站（已刷新）') === true"))?;
        self.capture("-client-connections")?;
        self.click("手动地址", &format!("{modal} .sd-tabs button"))?;
        self.wait_for(&format!(
            r#"(() => {{
                const modal = document.querySelector('{modal}');
                return !!modal?.querySelector('input[aria-label="服务端地址"]') && !!modal.querySelector('input[aria-label="服务端口"]') &&
                    Array.from(modal.querySelectorAll('button')).some(x => x.textContent.trim() === '测试连接');
            }})()"#
        ))?;
        self.pause(360)?;
        self.capture("-client-manual-connection")?;
        // Against prepared data, the chosen device also survives saving the dialog.
        if self.fixture("LUMINE_VERIFY_CONNECTION_SETTINGS") {
            self.click("局域网发现", &format!("{modal} .sd-tabs button"))?;
            self.wait_for(&discovered)?;
            self.run(format!("document.querySelector('{chosen}').click()"))?;
            self.wait_for(&format!("document.querySelector('{chosen}')?.checked === true"))?;
            self.click("保存", &format!("{modal} .sd-dialog-foot button"))?;
            self.wait_for("!document.querySelector('.connection-dialog')")?;
            self.click("连接设置", "[aria-labelledby=game-title] button")?;
            self.wait_for(&format!("document.querySelector('{chosen}')?.checked === true"))?;
            self.run(format!(
                "Array.from(document.querySelectorAll('{modal} input[name=lan-device]')).find(x => x.value === '').click()"
            ))?;
            self.click("保存", &format!("{modal} .sd-dialog-foot button"))?;
        } else {
            self.run(format!("document.querySelector('{modal} .sd-dialog-head button').click()"))?;
        }
        self.wait_for("!document.querySelector('.connection-dialog')")?;
        self.run("window.restoreLanDiscoverySamples()")
    }

    fn model_settings(&self) -> Result<()> {
        let edit = ".sd-dialog-layer[data-visible=true] .settings-dialog .settings-model-row button";
        let modal = ".sd-dialog-layer[data-visible=true] .model-settings-dialog";
        let tabs = format!("{modal} .model-profile-bar .sd-tabs button");
        let fusion = format!("document.querySelector('{modal} [data-setting=FUSED_FP8_DECODE] [role=switch]')");
        let return_to_settings =
            "!!document.querySelector('.sd-dialog-layer[data-visible=true] .settings-dialog') && !document.querySelector('.model-settings-dialog')";
        self.click("编辑", edit)?;
        // Centred profile tabs under the title, a scrolling list, and named controls.
        self.wait_for(&format!(
            r#"(() => {{
                const dialog = document.querySelector('{modal}');
                const tabs = dialog?.querySelector('.model-profile-bar .sd-tabs');
                const list = dialog?.querySelector('.model-settings-list');
                const title = dialog?.querySelector('.sd-dialog-head h2');
                if (!tabs || !list || !title || tabs.querySelectorAll('button').length !== 2) return false;
                const a = tabs.getBoundingClientRect(), b = dialog.getBoundingClientRect();
                const titleGap = a.top - title.getBoundingClientRect().bottom;
                const row = list.querySelector('[data-setting=SASH_CUDA_GRAPHS]');
                const context = list.querySelector('[data-setting=MAX_LEN] .context-length-control');
                const contextInput = context?.querySelector('input[type=number]');
                const presets = context?.querySelector('[role=combobox]');
                return Math.abs(a.left + a.width / 2 - b.left - b.width / 2) <= 1 &&
                    titleGap >= 4 && titleGap <= 20 &&
                    row?.querySelector('.setting-row-copy strong')?.textContent === 'CUDA Graph' &&
                    row.querySelector('.setting-row-hint')?.textContent.length > 0 &&
                    contextInput?.getAttribute('aria-label') === '上下文长度' &&
                    presets?.getAttribute('aria-label') === '上下文预设' &&
                    list.scrollHeight > list.clientHeight && list.scrollWidth <= list.clientWidth;
            }})()"#
        ))?;
        self.click("40 系", &tabs)?;
        let selected = format!("document.querySelector('{modal} [data-tab-active=true]')?.dataset.tabId");
        self.wait_for(&format!("{selected} === '40'"))?;
        self.pause(360)?;
        self.capture("-model-settings-40")?;
        let wide = self.size()?;
        self.resize(690., 650.)?;
        let outcome = (|| -> Result<()> {
            self.click("50 系", &tabs)?;
            self.wait_for(&format!("{selected} === '50' && window.innerWidth <= 700"))?;
            self.pause(360)?;
            self.capture("-model-settings-50")?;
            self.run(format!(
                "(() => {{ const list = document.querySelector('{modal} .model-settings-list'); list.scrollTop = list.scrollHeight; }})()"
            ))?;
            self.wait_for(&format!("document.querySelector('{modal} .model-settings-list').scrollTop > 0"))?;
            self.capture("-model-settings-scroll")
        })();
        self.resize(wide.0, wide.1)?;
        outcome?;

        // Against prepared data, a saved switch change must survive reopening the dialog.
        if self.fixture("LUMINE_VERIFY_MODEL_SETTINGS") {
            self.wait_for(&format!("{fusion}?.getAttribute('aria-checked') === 'false'"))?;
            self.run(format!("{fusion}.click()"))?;
            self.wait_for(&format!("{fusion}?.getAttribute('aria-checked') === 'true'"))?;
            self.click("保存", &format!("{modal} .sd-dialog-foot button"))?;
            self.wait_for(return_to_settings)?;
            self.click("编辑", edit)?;
            self.wait_for(&format!("document.querySelectorAll('{tabs}').length === 2"))?;
            self.click("50 系", &tabs)?;
            self.wait_for(&format!("{selected} === '50' && {fusion}?.getAttribute('aria-checked') === 'true'"))?;
            self.click("恢复默认", &format!("{modal} .sd-dialog-foot button"))?;
            self.wait_for(&format!("{fusion}?.getAttribute('aria-checked') === 'false'"))?;
            self.click("保存", &format!("{modal} .sd-dialog-foot button"))?;
        } else {
            self.run(format!("document.querySelector('{modal} .sd-dialog-head button').click()"))?;
        }
        self.wait_for(return_to_settings)
    }

    /// The update row shows a progress bar while a download runs, and locks its button.
    fn settings_update_progress(&self) -> Result<()> {
        let update = "document.querySelector('.settings-dialog .update-settings')";
        let downloaded = 16 * 1024 * 1024u64;
        let sample = update::Available::sample(update::Version::current().next_patch(), 3 * downloaded);
        bridge::publish(&self.app, "downloading", Some("update.downloading"), Some(&sample), downloaded, None);
        self.wait_for(&format!(
            "{update}.querySelector('progress')?.value === {downloaded} && {update}.querySelector('.settings-row button').disabled"
        ))?;
        self.capture("-settings-progress")?;
        bridge::publish(&self.app, "idle", Some(""), None, 0, None);
        self.wait_for(&format!(
            "!{update}.querySelector('progress') && !{update}.querySelector('.settings-row button').disabled"
        ))
    }

    /// The card title has exactly one status badge, flush right on its row, with the expected text.
    fn card_badge(&self, id: &str, label: Option<&str>) -> Result<()> {
        self.wait_for(&format!(
            r##"(() => {{
                const title = document.getElementById({});
                const heading = title?.parentElement;
                const badge = heading?.querySelector('.badge[role=status]');
                if (!badge || title.closest('section').querySelectorAll('.badge').length !== 1) return false;
                const expected = {};
                if (expected && badge.textContent !== expected) return false;
                const a = title.getBoundingClientRect(), b = badge.getBoundingClientRect(), h = heading.getBoundingClientRect();
                return b.width > 0 && b.left >= a.right && Math.abs(b.right - h.right) <= 1 &&
                    Math.abs(a.top + a.height / 2 - b.top - b.height / 2) <= 1;
            }})()"##,
            literal(id),
            label.map_or_else(|| "null".to_string(), literal)
        ))
    }

    /// The client card's badge follows the connection states the server reports.
    fn client_connection_badges(&self) -> Result<()> {
        let narrow = self.size()?;
        self.run(
            r##"(() => {
                const original = window.fetch;
                window.restoreStatusSamples = () => { window.fetch = original; delete window.statusSample; delete window.restoreStatusSamples; };
                const examples = [
                    { state: 'idle', lan: { found: false, searching: true } },
                    { state: 'idle', lan: { found: true } },
                    { state: 'running', lan: { found: true, transport: 'p2p', link: 'quic' } },
                    { state: 'running', lan: { found: true, transport: 'http' } },
                    { state: 'error', exit_code: 1, lan: { found: false, searching: true } },
                ];
                window.statusSample = 0;
                window.fetch = async (path, options) => {
                    const sample = examples[window.statusSample];
                    const response = await original.call(window, path, options);
                    if (!response.ok || (path !== '/api/state' && path !== '/api/setup')) return response;
                    const next = await response.json();
                    if (path === '/api/setup' && next.runtime) next.runtime.state = 'ready';
                    if (path === '/api/state' && next.settings.mode === 'client') {
                        next.client.state = sample.state;
                        next.client.exit_code = sample.exit_code;
                        next.lan = sample.lan;
                    }
                    return new Response(JSON.stringify(next), { headers: { 'Content-Type': 'application/json' } });
                };
            })()"##,
        )?;
        let outcome = (|| -> Result<()> {
            self.resize(1120., 770.)?;
            self.wait_for("window.innerWidth >= 1100")?;
            self.card_badge("game-title", Some("正在寻找服务端"))?;
            self.capture("-client-searching")?;
            self.resize(narrow.0, narrow.1)?;
            let labels = ["已找到服务端", "运行中 · P2P 直连 · QUIC", "运行中 · 局域网 HTTP", "异常退出"];
            for (index, label) in labels.iter().enumerate() {
                self.run(format!("window.statusSample = {}", index + 1))?;
                self.card_badge("game-title", Some(label))?;
                // While a client is running the run mode is locked.
                if index == 1 {
                    self.capture("-client-connected")?;
                    self.open_settings()?;
                    self.wait_for(
                        "Array.from(document.querySelectorAll('.settings-dialog .run-mode button')).every(button => button.matches(':disabled'))",
                    )?;
                    self.pause(360)?;
                    self.capture("-settings-locked")?;
                    self.close_settings()?;
                }
            }
            Ok(())
        })();
        self.resize(narrow.0, narrow.1)?;
        outcome?;
        self.run("window.restoreStatusSamples()")
    }

    /// A log dialog's list fits its box, ends at the bottom and keeps at most 48 rows.
    fn log_dialog(&self, title: &str, suffix: &str) -> Result<()> {
        const LAYER: &str = ".sd-dialog-layer[data-visible=true]";
        self.click(title, "button")?;
        self.wait_for(&format!(
            r##"(() => {{
                const dialog = document.querySelector('{LAYER} .log-dialog');
                if (dialog?.querySelector('h2')?.textContent !== {}) return false;
                const actions = Array.from(dialog.querySelectorAll('.sd-dialog-foot button'));
                if (!actions.length || actions.some(button => button.offsetHeight > 48 || button.scrollWidth > button.clientWidth)) return false;
                const output = dialog.querySelector('.log-output');
                return output ? output.clientHeight > 0 && output.scrollWidth <= output.clientWidth &&
                    output.scrollHeight - output.clientHeight - output.scrollTop <= 2 &&
                    output.querySelectorAll('[data-log-row]').length <= 48
                    : dialog.querySelector('.log-empty')?.textContent === '暂无日志';
            }})()"##,
            literal(title)
        ))?;
        if suffix == "-server-log" && self.fixture("LUMINE_VERIFY_LOG_SCROLL") {
            self.log_scrolling(LAYER, &self.fixture_data().join("logs").join("server.out.log"))?;
        }
        self.pause(360)?;
        self.capture(suffix)?;
        self.click("关闭", &format!("{LAYER} button"))?;
        self.wait_for(&format!("!document.querySelector('{LAYER}')"))
    }

    /// A long server log follows its bottom, keeps the reader's place while it grows, and follows
    /// again once the reader returns to the end.
    fn log_scrolling(&self, layer: &str, file: &Path) -> Result<()> {
        use std::io::Write;

        let row = "[data-log-row]";
        let scroller = format!("document.querySelector('{layer} .log-output')");
        let check = |code: &str| format!("(() => {{ const root = {scroller}; {code} }})()");
        let at_bottom = "root.scrollHeight - root.clientHeight - root.scrollTop <= 2";
        let bounded = format!("root.querySelectorAll('{row}').length <= 48");
        let append = |text: &str| -> Result<()> {
            let mut file = std::fs::OpenOptions::new().append(true).create(true).open(file)?;
            file.write_all(text.as_bytes())?;
            Ok(())
        };

        self.wait_for(&check(&format!(
            "return root.scrollHeight > 200000 && {bounded} && {at_bottom} && root.textContent.includes('验收日志 12000');"
        )))?;
        append("底部跟随测试\n")?;
        self.wait_for(&check(&format!("return {at_bottom} && root.textContent.includes('底部跟随测试');")))?;

        self.run(format!("{scroller}.scrollTop = 105000"))?;
        let first_visible = format!(
            "Array.from(root.querySelectorAll('{row}')).find(x => x.offsetTop + x.offsetHeight > root.scrollTop && x.offsetTop < root.scrollTop + root.clientHeight)"
        );
        self.wait_for(&check(&format!(
            "const line = {first_visible}; if (!line || root.scrollTop !== 105000) return false; \
             window.logReadingAnchor = {{ id: line.dataset.logRow, offset: line.offsetTop - root.scrollTop }}; return true;"
        )))?;
        let mut growth = String::new();
        for _ in 0..40 {
            growth.push_str("阅读历史时追加日志\n");
        }
        append(&growth)?;
        self.wait_for(&check(&format!(
            "const line = {first_visible}; const anchor = window.logReadingAnchor; \
             return root.scrollTop < 104500 && line?.dataset.logRow === anchor.id && \
             Math.abs(line.offsetTop - root.scrollTop - anchor.offset) <= 1 && {bounded};"
        )))?;
        self.capture("-log-reading-history")?;

        self.run(check("root.scrollTop = root.scrollHeight;"))?;
        self.wait_for(&check(&format!("return {at_bottom} && root.textContent.includes('阅读历史时追加日志');")))?;
        append("回到底部后继续跟随\n")?;
        self.wait_for(&check(&format!(
            "return {at_bottom} && {bounded} && root.textContent.includes('回到底部后继续跟随');"
        )))
    }

    /// The overlay is started once as its own process, and once in this process to be looked at.
    fn overlay(&self) -> Result<()> {
        self.standalone_overlay()?;
        // Only the in-process visual check can share the main panel's profile.
        let overlay = overlay::open(&self.app, &self.root, &self.data, win::Window::default())?;
        overlay.show()?;
        if overlay.styles() & overlay::REQUIRED != overlay::REQUIRED {
            return Err(Failure::invalid("游戏浮窗未保留鼠标穿透和不抢焦点样式。"));
        }
        overlay.wait_for("!!document.querySelector('.overlay-idle')")?;
        let panels = overlay.panels()?;
        let spread = panels.iter().fold(None::<win::Rect>, |union, bounds| {
            Some(match union {
                None => *bounds,
                Some(union) => win::Rect {
                    left: union.left.min(bounds.left),
                    top: union.top.min(bounds.top),
                    right: union.right.max(bounds.right),
                    bottom: union.bottom.max(bounds.bottom),
                },
            })
        });
        let spread = spread.ok_or_else(|| Failure::invalid("游戏浮窗还没有报告面板位置。"))?;
        if spread.width() >= overlay.client_width()? - 24 {
            return Err(Failure::invalid("游戏浮窗的等待提示占满了宽度。"));
        }
        overlay.check_region()?;
        overlay.capture(&self.frame("-overlay-empty"))?;

        let executed = serde_json::json!({
            "step": 1, "status": "executed", "latency_ms": 700, "discard_reason": null,
            "actions": [[[-1, -1, 1], ["w", "RMB"]]],
        });
        overlay.post(serde_json::json!({ "thoughts": ["#1  向前移动至测试标记。"], "steps": [executed] }).to_string())?;
        overlay.wait_for(
            "document.querySelector('.overlay-operation-text')?.innerText === '按住 W 和 鼠标右键 · 鼠标向左上移动 · 向上滚动滚轮' && \
             document.querySelector('.overlay-step:last-child')?.innerText === '0.70 秒'",
        )?;
        overlay.wait_for(overlay::PANEL_STYLE)?;
        overlay.check_region()?;
        overlay.capture(&self.frame("-overlay-feed"))?;
        // The status capsule is a pill of its own shape above the panels.
        overlay.post(
            serde_json::json!({ "thoughts": ["#1  向前移动至测试标记。"], "steps": [executed], "activity": "waiting_frame" })
                .to_string(),
        )?;
        overlay.wait_for("document.querySelector('.overlay-status')?.innerText === '等待新画面'")?;
        overlay.check_region()?;
        overlay.capture(&self.frame("-overlay-activity"))?;
        overlay.post(r#"{"channel":"locale","locale":"en-US"}"#.to_string())?;
        overlay.wait_for(
            "document.querySelector('.overlay-operation-text')?.innerText === 'Hold W and right mouse button · Move mouse up-left · Scroll up'",
        )?;
        overlay.capture(&self.frame("-overlay-en"))?;
        overlay.post(r#"{"channel":"locale","locale":"zh-CN"}"#.to_string())?;

        // Long content in a narrow window wraps inside its panel instead of widening it.
        overlay.resize(400.)?;
        let paragraph = "路".repeat(160);
        let discarded =
            serde_json::json!({ "step": 3, "status": "discarded", "latency_ms": 1501, "discard_reason": "observation_expired", "actions": [] });
        let empty = serde_json::json!({ "step": 2, "status": "empty_action", "latency_ms": 1500, "discard_reason": null, "actions": [] });
        overlay.post(
            serde_json::json!({ "thoughts": [format!("#2  {paragraph}"), "#1  上一条推理"], "steps": [discarded, empty, executed] })
                .to_string(),
        )?;
        overlay.wait_for(
            "document.querySelectorAll('.overlay-thoughts p').length === 2 && \
             Array.from(document.querySelectorAll('.overlay-operation-text')).map(x => x.innerText).slice(0, 2).join('|') === \
             '画面过期，已跳过|无键鼠输入' && window.innerWidth <= 400 && \
             Array.from(document.querySelectorAll('.overlay-lines')).every(x => x.scrollWidth <= x.clientWidth && x.scrollHeight <= x.clientHeight + 1)",
        )?;
        overlay.capture(&self.frame("-overlay-long"))?;
        overlay.check_region()?;
        overlay.close();
        Ok(())
    }

    /// Starts `Lumine2.exe --game-overlay` against the main window, as the game client does, and
    /// checks that it reports readiness and leaves cleanly once its pipe closes.
    fn standalone_overlay(&self) -> Result<()> {
        let mut child = Command::new(self.root.join("Lumine2.exe"))
            .arg("--game-overlay")
            .arg(self.handle.0.to_string())
            .current_dir(&self.root)
            .creation_flags(CREATE_NO_WINDOW.0)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .map_err(|_| Failure::invalid("无法启动独立游戏浮窗。"))?;
        let (ready, errors) = (first_line(&mut child), rest_of(&mut child));
        let outcome = self.wait_standalone(&mut child, ready, errors);
        // Never leave the helper behind.
        if !matches!(child.try_wait(), Ok(Some(_))) {
            let _ = child.kill();
            let _ = child.wait();
        }
        outcome
    }

    fn wait_standalone(
        &self,
        child: &mut std::process::Child,
        ready: mpsc::Receiver<Option<String>>,
        errors: mpsc::Receiver<String>,
    ) -> Result<()> {
        let deadline = Instant::now() + Duration::from_secs(12);
        let first = loop {
            match ready.try_recv() {
                Ok(line) => break line,
                Err(mpsc::TryRecvError::Disconnected) => break None,
                Err(mpsc::TryRecvError::Empty) => {}
            }
            if Instant::now() > deadline {
                break None;
            }
            win::delay(Duration::from_millis(20)).then_some(()).ok_or_else(Failure::cancelled)?;
        };
        if first.as_deref() != Some(overlay::READY) {
            let detail = if matches!(child.try_wait(), Ok(Some(_))) {
                errors.recv_timeout(Duration::from_secs(2)).unwrap_or_default()
            } else {
                String::new()
            };
            return Err(Failure::invalid(format!("独立游戏浮窗未就绪。{detail}")));
        }
        // Closing the pipe is the game client's signal to go.
        drop(child.stdin.take());
        let deadline = Instant::now() + Duration::from_secs(5);
        loop {
            match child.try_wait() {
                Ok(Some(status)) if status.code() == Some(0) => return Ok(()),
                Ok(Some(_)) => break,
                Ok(None) => {}
                Err(_) => break,
            }
            if Instant::now() > deadline {
                break;
            }
            win::delay(Duration::from_millis(20)).then_some(()).ok_or_else(Failure::cancelled)?;
        }
        Err(Failure::invalid("关闭日志管道后，独立游戏浮窗未正常退出。"))
    }
}

/// Reads the first line a child writes to stdout, off the window thread.
fn first_line(child: &mut std::process::Child) -> mpsc::Receiver<Option<String>> {
    let (send, line) = mpsc::channel();
    let stdout = child.stdout.take();
    std::thread::spawn(move || {
        let line = stdout.and_then(|mut stdout| {
            let mut bytes = Vec::new();
            let read = BufReader::new(&mut stdout).read_until(b'\n', &mut bytes);
            read.ok().map(|_| String::from_utf8_lossy(&bytes).trim_end().to_string())
        });
        let _ = send.send(line);
    });
    line
}

/// Collects everything a child writes to stderr, off the window thread.
fn rest_of(child: &mut std::process::Child) -> mpsc::Receiver<String> {
    let (send, text) = mpsc::channel();
    let stderr = child.stderr.take();
    std::thread::spawn(move || {
        let text = stderr
            .and_then(|mut stderr| {
                let mut bytes = Vec::new();
                stderr.read_to_end(&mut bytes).ok().map(|_| String::from_utf8_lossy(&bytes).into_owned())
            })
            .unwrap_or_default();
        let _ = send.send(text);
    });
    text
}
