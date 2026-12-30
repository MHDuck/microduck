package cn.microduck.controller;

import android.Manifest;
import android.app.Activity;
import android.content.*;
import android.content.pm.PackageManager;
import android.database.Cursor;
import android.net.Uri;
import android.net.wifi.WifiManager;
import android.os.*;
import android.provider.OpenableColumns;
import android.provider.Settings;
import android.webkit.*;
import android.view.WindowInsets;
import android.widget.FrameLayout;
import org.json.*;
import java.io.*;
import java.net.*;
import java.nio.charset.StandardCharsets;
import java.util.*;
import java.util.concurrent.*;

public final class MainActivity extends Activity {
    private WebView web;
    private DuckBle ble;
    private PhoneSpeech phoneSpeech;
    private JSONObject phoneSpeechRequest;
    private volatile String phoneControlSession = "";
    private boolean speechPermissionPending;
    private WifiNetwork wifiNetwork;
    private volatile WifiNetwork.Route route;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final ExecutorService network = Executors.newFixedThreadPool(4);
    private final ExecutorService bluetooth = Executors.newSingleThreadExecutor();
    private final ExecutorService motion = Executors.newSingleThreadExecutor();
    private volatile String host = "", token = "", connectionMode = "";
    private volatile boolean foreground = true;
    private volatile boolean manualHeld = false;
    private volatile int motionEpoch = 0;
    private volatile int connectionEpoch = 0;
    private final java.util.concurrent.atomic.AtomicLong controlSequence = new java.util.concurrent.atomic.AtomicLong();
    private String serial = "default", lastAddress = "", bleHost = "";
    private JSONObject permissionRequest;
    private volatile UploadRequest uploadRequest;
    private Uri selectedUpload;
    private static final class UploadRequest {
        final JSONObject request;
        final String host, token, mode;
        final int generation;
        final WifiNetwork.Route route;
        UploadRequest(JSONObject request, String host, String token, String mode, int generation, WifiNetwork.Route route) {
            this.request = request; this.host = host; this.token = token; this.mode = mode;
            this.generation = generation; this.route = route;
        }
    }
    private static final int PERMISSIONS = 10, FILE_PICK = 11, SPEECH_PERMISSION = 12;
    private static final Set<String> BLE_METHODS = new HashSet<>(Arrays.asList("hello", "system.info", "system.setName", "net.status", "net.scan", "net.connect", "net.forget", "robot.health", "update.check", "update.status", "update.apply"));
    interface Task { Object run() throws Exception; }

    @Override public void onCreate(Bundle state) {
        super.onCreate(state);
        web = new WebView(this);
        web.setBackgroundColor(0xff0c121b);
        FrameLayout frame = new FrameLayout(this);
        frame.addView(web, new FrameLayout.LayoutParams(-1, -1));
        setContentView(frame);
        frame.setOnApplyWindowInsetsListener((view, insets) -> {
            if (Build.VERSION.SDK_INT >= 30) {
                android.graphics.Insets bars = insets.getInsets(WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout());
                android.graphics.Insets keyboard = insets.getInsets(WindowInsets.Type.ime());
                view.setPadding(bars.left, bars.top, bars.right, Math.max(bars.bottom, keyboard.bottom));
                return WindowInsets.CONSUMED;
            }
            return insets;
        });
        WebSettings settings = web.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setAllowFileAccess(false);
        settings.setAllowContentAccess(false);
        settings.setMediaPlaybackRequiresUserGesture(false);
        settings.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        web.setWebViewClient(new WebViewClient() {
            @Override public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) { return true; }
            @Override public WebResourceResponse shouldInterceptRequest(WebView view, WebResourceRequest request) {
                Uri uri = request.getUrl();
                if (!"app.microduck.local".equals(uri.getHost())) return null;
                String path = uri.getPath();
                if (path == null || path.contains("..")) return empty();
                try {
                    String file = path.replaceFirst("^/", "");
                    String mime = file.endsWith(".js") ? "application/javascript" : file.endsWith(".css") ? "text/css" : file.endsWith(".svg") ? "image/svg+xml" : "text/html";
                    return new WebResourceResponse(mime, "UTF-8", getAssets().open(file));
                } catch (IOException e) { return empty(); }
            }
        });
        web.setWebChromeClient(new WebChromeClient());
        WebView.setWebContentsDebuggingEnabled((getApplicationInfo().flags & android.content.pm.ApplicationInfo.FLAG_DEBUGGABLE) != 0);
        web.addJavascriptInterface(new Bridge(), "DuckNative");
        ble = new DuckBle(this, message -> {
            if ("disconnected".equals(message.optString("type"))) main.post(() -> bleHost = "");
            event(message);
        });
        phoneSpeech = new PhoneSpeech(this, main, new PhoneSpeech.Listener() {
            public boolean current(int generation) { return foreground && !isDestroyed() && generation == connectionEpoch && !connectionMode.isEmpty(); }
            public void event(String session, String state, String text) {
                MainActivity.this.event(DuckBle.obj("type", "phoneSpeech", "session", session, "state", state, "text", text));
            }
            public void result(String session, String text, boolean onDevice, String error) {
                JSONObject request = phoneSpeechRequest;
                if (request == null || !session.equals(request.optString("session"))) return;
                phoneSpeechRequest = null;
                if (error != null && session.equals(phoneControlSession)) phoneControlSession = "";
                answer(request, error == null ? DuckBle.obj("session", session, "text", text, "onDevice", onDevice) : null,
                    error == null ? null : new IllegalStateException(error));
            }
        });
        wifiNetwork = new WifiNetwork(this, main, (generation, target, reason) -> {
            if (generation != connectionEpoch) return;
            cancelPhoneSpeech("手机网络已变化，已取消本次语音");
            connectionEpoch++; motionEpoch++; manualHeld = false;
            route = null; token = ""; connectionMode = "";
            event(DuckBle.obj("type", "networkLost", "host", target, "reason", reason));
        });
        lastAddress = getPreferences(MODE_PRIVATE).getString("lastAddress", "");
        try {
            String html = new String(readBounded(getAssets().open("index.html"), 2 * 1024 * 1024), StandardCharsets.UTF_8);
            web.loadDataWithBaseURL("http://app.microduck.local/", html, "text/html", "UTF-8", null);
        } catch (IOException e) { throw new IllegalStateException("缺少客户端界面", e); }
    }
    private WebResourceResponse empty() { return new WebResourceResponse("text/plain", "UTF-8", new ByteArrayInputStream(new byte[0])); }
    private void event(JSONObject event) { main.post(() -> { if (!isDestroyed()) web.evaluateJavascript("window.duckNativeEvent&&window.duckNativeEvent(" + event + ")", null); }); }
    private void answer(JSONObject request, Object result, Throwable error) {
        JSONObject response = DuckBle.obj("id", request.opt("id"));
        try {
            if (error == null) response.put("result", result == null ? JSONObject.NULL : result);
            else {
                while ((error instanceof ExecutionException || error instanceof CompletionException) && error.getCause() != null) error = error.getCause();
                String message = error instanceof SocketTimeoutException ? "鸭子响应超时，请检查 Wi-Fi 和板端配套服务" : error.getMessage();
                response.put("error", message == null ? error.getClass().getSimpleName() : message);
            }
        } catch (JSONException ignored) { }
        main.post(() -> { if (!isDestroyed()) web.evaluateJavascript("window.duckNativeResult&&window.duckNativeResult(" + response + ")", null); });
    }
    private void work(ExecutorService executor, JSONObject request, Task task) {
        executor.execute(() -> { try { answer(request, task.run(), null); } catch (Exception e) { answer(request, null, e); } });
    }
    private Object onMain(Task task) throws Exception {
        CompletableFuture<Object> result = new CompletableFuture<>();
        main.post(() -> { try { result.complete(task.run()); } catch (Exception e) { result.completeExceptionally(e); } });
        return result.get(5, TimeUnit.SECONDS);
    }
    final class Bridge {
        @JavascriptInterface public void send(String json) {
            try { JSONObject request = new JSONObject(json); main.post(() -> dispatch(request)); }
            catch (JSONException ignored) { }
        }
    }
    private JSONObject provisionWifi(JSONObject params, boolean useSaved, int generation) throws Exception {
        String ssid = params.getString("ssid");
        WifiProfiles profiles = useSaved ? WifiProfiles.load(this) : null;
        String password = useSaved ? profiles.password(ssid) : params.optString("psk", "");
        JSONObject credentials = DuckBle.obj("ssid", ssid);
        if (!password.isEmpty()) credentials.put("psk", password);
        if (generation != connectionEpoch) throw new IllegalStateException("连接已切换，请重新选择鸭子");
        JSONObject result;
        try {
            result = ble.rpc("net.connect", credentials, 110000);
        } catch (Exception error) {
            if (!useSaved) throw error;
            throw new IllegalStateException("蓝牙配网未收到确认，请刷新鸭子网络状态");
        }
        if (generation != connectionEpoch) throw new IllegalStateException("连接已切换，请刷新鸭子网络状态");
        if (!"connected".equals(result.optString("outcome")) || !ssid.equals(result.optString("ssid", ssid))) {
            return DuckBle.obj("outcome", "failed", "reason", result.optString("reason"));
        }
        JSONObject reply = DuckBle.obj("outcome", "connected");
        try {
            if (profiles == null) profiles = WifiProfiles.load(this);
            profiles.remember(ssid, password);
            profiles.save(this);
            reply.put("ssids", new JSONArray(profiles.names()));
        } catch (Exception error) {
            // Provisioning succeeded independently of the local keystore.
            reply.put("profileWarning", true);
        }
        return reply;
    }

    private void dispatch(JSONObject r) {
        try {
            String op = r.getString("op");
            if ((Arrays.asList("scan", "connect").contains(op) || op.equals("wifiInfo") && r.optBoolean("requestPermission", false)) && !permissions(r, op)) return;
            switch (op) {
                case "phoneSpeechInfo": answer(r, DuckBle.obj("available", phoneSpeech.available(), "onDevice", true, "engine", "vosk", "ready", phoneSpeech.ready(), "readyLanguage", phoneSpeech.readyLanguage(), "languages", new JSONArray(Arrays.asList("zh", "en"))), null); break;
                case "phoneSpeechStart": {
                    if (!foreground || connectionMode.isEmpty()) throw new IllegalStateException("请在前台连接鸭子后，再按住说话");
                    String session = r.getString("session");
                    String language = r.optString("language", "zh");
                    if (!session.matches("[A-Za-z0-9_-]{1,80}")) throw new IllegalArgumentException("语音会话无效");
                    if (phoneSpeech.busy()) throw new IllegalStateException("手机正在识别，请先取消或等待本次结束");
                    if (!phoneSpeech.available(language)) throw new IllegalStateException("APP 内置语音模型缺失，请重新安装完整 APK");
                    if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) {
                        if (permissionRequest != null || speechPermissionPending) throw new IllegalStateException("请先完成系统权限选择，之后重新按住说话");
                        speechPermissionPending = true;
                        requestPermissions(new String[]{Manifest.permission.RECORD_AUDIO}, SPEECH_PERMISSION);
                        throw new IllegalStateException("首次使用需要麦克风权限；授权后请重新按住说话");
                    }
                    phoneSpeechRequest = r;
                    phoneControlSession = session;
                    try { phoneSpeech.start(session, connectionEpoch, language); }
                    catch (RuntimeException error) { phoneSpeechRequest = null; phoneControlSession = ""; throw error; }
                    break;
                }
                case "phoneSpeechFinish": {
                    boolean finished = phoneSpeech.finishRecording(r.getString("session"));
                    answer(r, DuckBle.obj("ok", true, "finished", finished), null);
                    break;
                }
                case "phoneSpeechCancel": {
                    String session = r.has("session") ? r.getString("session") : null;
                    if (session == null || session.equals(phoneControlSession)) phoneControlSession = "";
                    boolean cancelled = phoneSpeech.cancel(session, "已取消本次手机语音识别");
                    answer(r, DuckBle.obj("ok", true, "cancelled", cancelled), null);
                    break;
                }
                case "scan": ble.scan(lastAddress); answer(r, DuckBle.obj("scanning", true), null); break;
                case "connect": {
                    cancelPhoneSpeech("连接正在切换，已取消本次语音");
                    release();
                    wifiNetwork.clear(); route = null;
                    final int generation = ++connectionEpoch;
                    token = ""; host = ""; bleHost = ""; connectionMode = ""; motionEpoch++;
                    ble.stopScan();
                    work(bluetooth, r, () -> {
                        JSONObject result = ble.connect(r.getString("address"));
                        return onMain(() -> {
                            if (generation != connectionEpoch) throw new IllegalStateException("连接已切换，请重新选择设备");
                            host = bleHost = cleanHost(result.optString("host", ""), true);
                            serial = result.optString("serial", r.getString("address"));
                            lastAddress = r.getString("address");
                            getPreferences(MODE_PRIVATE).edit().putString("lastAddress", lastAddress).apply();
                            return result;
                        });
                    }); break;
                }
                case "disconnect":
                    cancelPhoneSpeech("连接已断开，已取消本次语音");
                    release(); connectionEpoch++; wifiNetwork.clear(); route = null; ble.disconnect(); host = ""; bleHost = ""; token = ""; connectionMode = ""; serial = "default";
                    answer(r, DuckBle.obj("ok", true), null); event(DuckBle.obj("type", "disconnected")); break;
                case "wifiProfiles":
                case "forgetWifiProfile": {
                    work(bluetooth, r, () -> {
                        WifiProfiles profiles = WifiProfiles.load(this);
                        if ("forgetWifiProfile".equals(r.getString("op"))) {
                            profiles.forget(r.getString("ssid"));
                            profiles.save(this);
                        }
                        return DuckBle.obj("ssids", new JSONArray(profiles.names()));
                    }); break;
                }
                case "bleRpc": {
                    if (!BLE_METHODS.contains(r.getString("method"))) throw new IllegalArgumentException("不允许此蓝牙操作");
                    final String method = r.getString("method");
                    final JSONObject params = r.optJSONObject("params") == null ? new JSONObject() : r.getJSONObject("params");
                    if (method.equals("update.apply")) {
                        if (!foreground || !"daemon".equals(params.optString("component"))
                            || params.optJSONObject("target") == null || params.getJSONObject("target").length() != 1
                            || !params.getJSONObject("target").optString("exact").matches("[0-9]+\\.[0-9]+\\.[0-9]+")
                            || params.optJSONObject("options") == null || params.getJSONObject("options").length() != 0)
                            throw new IllegalArgumentException("升级只允许安装已确认的正式版本");
                    }
                    final int generation = connectionEpoch;
                    work(bluetooth, r, () -> {
                        if (method.equals("net.connect")) {
                            if (!r.optBoolean("useDeviceProfile")) return provisionWifi(params, r.optBoolean("useSaved"), generation);
                            // No password crosses the bridge or replaces a saved Android credential.
                            if (generation != connectionEpoch) throw new IllegalStateException("连接已切换");
                            return ble.rpc(method, DuckBle.obj("ssid", params.getString("ssid")), 110000);
                        }
                        JSONObject value = ble.rpc(method, params, method.equals("update.apply") ? 3600000 : 110000);
                        if (method.equals("net.status")) {
                            String next = cleanHost(value.optString("ip4", ""), true);
                            return onMain(() -> {
                                if (generation != connectionEpoch) throw new IllegalStateException("连接已切换");
                                // A discovery snapshot must not tear down a working LAN session.
                                // Explicit login owns target changes, including a new DHCP address.
                                bleHost = next;
                                if (route == null && connectionMode.isEmpty()) host = next;
                                return value;
                            });
                        }
                        return value;
                    }); break;
                }
                case "login": {
                    cancelPhoneSpeech("连接正在切换，已取消本次语音");
                    final String mode = r.optString("mode", "web");
                    if (!Arrays.asList("web", "service").contains(mode)) throw new IllegalArgumentException("连接模式无效，请重新连接鸭子");
                    final String pin = mode.equals("service") ? BleHandshake.sessionPin(r.has("pin") ? r.getString("pin") : "") : "";
                    final String selected = cleanHost(r.optString("host", host), false);
                    release();
                    final int generation = ++connectionEpoch;
                    // DHCP may change the paired duck's IP while the old route is still bound.
                    if (!selected.equals(host) && !selected.equals(bleHost)) { ble.disconnect(); bleHost = ""; serial = "default"; event(DuckBle.obj("type", "disconnected", "transport", "ble")); }
                    host = selected; token = ""; connectionMode = ""; route = null;
                    final WifiNetwork.Route selectedRoute = wifiNetwork.acquire(generation, selected);
                    route = selectedRoute;
                    work(network, r, () -> {
                        try {
                            final JSONObject value;
                            if (mode.equals("web")) {
                                JSONObject discovered;
                                try {
                                    WebEndpoint.Result endpoint = WebEndpoint.discover(selected, selectedRoute::open);
                                    discovered = DuckBle.obj("host", selected, "mode", "web", "signallingPort", endpoint.signallingPort);
                                    if (endpoint.apiVersion != null) discovered.put("apiVersion", endpoint.apiVersion);
                                } catch (IOException error) {
                                    IOException diagnosis = selectedRoute.failure("8080 网页入口探测", "http://" + selected + ":8080/", error);
                                    if (!WebEndpoint.canFallback(error)) throw diagnosis;
                                    discovered = DuckBle.obj("host", selected, "mode", "web", "signallingPort", 8443,
                                        "discoveryWarning", diagnosis.getMessage() + "；将尝试默认控制端口 8443，仍需完成真实控制连接");
                                }
                                value = discovered;
                            } else {
                                value = http("POST", "/api/session", DuckBle.obj("pin", pin), selected, "", selectedRoute);
                            }
                            return onMain(() -> {
                                if (generation != connectionEpoch || !wifiNetwork.isCurrent(selectedRoute, generation)) throw new IllegalStateException("连接已切换，已忽略旧的登录响应");
                                if (mode.equals("service")) token = value.getString("token");
                                connectionMode = mode;
                                value.put("mode", mode); value.put("network", selectedRoute.info()); value.put("networkGeneration", generation);
                                value.remove("token"); value.put("host", selected);
                                return value;
                            });
                        } catch (Exception error) {
                            onMain(() -> { if (generation == connectionEpoch) { wifiNetwork.release(generation); route = null; token = ""; connectionMode = ""; } return null; });
                            throw error;
                        }
                    }); break;
                }
                case "releaseNetwork": {
                    String target = cleanHost(r.getString("host"), false);
                    int generation = r.getInt("generation");
                    boolean released = generation == connectionEpoch && target.equals(host) && wifiNetwork.release(generation);
                    if (released) { cancelPhoneSpeech("控制连接已结束，已取消本次语音"); connectionEpoch++; motionEpoch++; manualHeld = false; route = null; token = ""; connectionMode = ""; }
                    answer(r, DuckBle.obj("ok", true, "released", released), null);
                    break;
                }
                case "setIdentity": {
                    String identityHost = cleanHost(r.getString("host"), false);
                    if (!identityHost.equals(host) || connectionMode.isEmpty()) throw new IllegalStateException("连接已切换，已忽略旧的设备信息");
                    String identitySerial = r.getString("serial").trim();
                    if (identitySerial.isEmpty() || identitySerial.length() > 128 || identitySerial.matches("(?s).*\\p{Cntrl}.*")) throw new IllegalArgumentException("鸭子设备序列号无效");
                    serial = identitySerial;
                    answer(r, DuckBle.obj("ok", true, "serial", serial), null);
                    break;
                }
                case "controlEnvelope": {
                    JSONObject command = r.getJSONObject("body");
                    String kind = command.optString("kind");
                    checkPhoneSession(r.optString("phoneSession", ""));
                    if (!connectionMode.equals("service") || token.isEmpty()) throw new IllegalStateException("该功能需要先连接鸭子的增强服务");
                    if (!foreground && !Arrays.asList("stop", "release").contains(kind)) throw new IllegalStateException("控制已暂停，请回到前台重新操作");
                    if (Arrays.asList("stop", "release", "relax", "mode").contains(kind)) motionEpoch++;
                    trackManual(command);
                    command.put("seq", controlSequence.incrementAndGet());
                    answer(r, DuckBle.obj("token", token, "command", command), null);
                    break;
                }
                case "request": {
                    String path = r.getString("path"), method = r.optString("method", "GET");
                    if (!path.matches("/api/(diagnostics|status|voice|control|detection|system/power|models(?:/apply|/[A-Za-z0-9_-]+)?|audio(?:/play|/stop|/[A-Za-z0-9_-]+|/overrides/[a-z]+)?)")) throw new IllegalArgumentException("接口路径无效");
                    final boolean webAudio = r.optBoolean("audioLibrary", false);
                    final boolean webModels = r.optBoolean("modelLibrary", false);
                    if (webAudio) validateAudioLibraryRequest(connectionMode, method, path);
                    if (webModels) validateModelLibraryRequest(connectionMode, method, path);
                    final String modelPin = webModels && !method.equals("GET") ? modelWritePin(r.optString("modelPin", "")) : "";
                    if (!Arrays.asList("GET", "POST", "DELETE").contains(method)) throw new IllegalArgumentException("请求方法无效");
                    if (path.equals("/api/diagnostics") && !method.equals("GET")) throw new IllegalArgumentException("硬件诊断接口只允许读取");
                    boolean isControl = path.equals("/api/control");
                    boolean isPower = path.equals("/api/system/power");
                    JSONObject command = r.optJSONObject("body");
                    final String phoneSession = r.optString("phoneSession", "");
                    checkPhoneSession(phoneSession);
                    final boolean stopOnly = method.equals("POST") && isControl && command != null && Arrays.asList("stop", "release").contains(command.optString("kind"));
                    if (!method.equals("GET") && !stopOnly && !foreground) throw new IllegalStateException("控制已暂停，请回到前台重新操作");
                    if (isPower) {
                        if (!method.equals("POST") || command == null || !Arrays.asList("reboot", "shutdown", "confirm_idle").contains(command.optString("action"))) throw new IllegalArgumentException("电源操作无效");
                        if (!foreground) throw new IllegalStateException("请回到前台重新确认电源操作");
                        cancelPhoneSpeech("正在执行电源操作，已取消本次语音");
                        motionEpoch++; manualHeld = false;
                    }
                    if (isControl && command != null) command.put("seq", controlSequence.incrementAndGet());
                    if (isControl && command != null) trackManual(command);
                    if (isControl && command != null && Arrays.asList("stop", "release", "relax", "mode").contains(command.optString("kind"))) motionEpoch++;
                    final int epoch = motionEpoch;
                    final int requestGeneration = connectionEpoch;
                    final long queuedAt = SystemClock.elapsedRealtime();
                    final String requestHost = host, requestToken = token;
                    final WifiNetwork.Route requestRoute = route;
                    work(isControl ? motion : network, r, () -> {
                        JSONObject body = r.optJSONObject("body");
                        if (!method.equals("GET")) validateQueuedWrite(stopOnly, foreground, requestGeneration, connectionEpoch, epoch, motionEpoch, phoneSession, phoneControlSession);
                        if (isControl && body != null && body.optString("kind").equals("manual") && SystemClock.elapsedRealtime() - queuedAt > 250) throw new IllegalStateException("运动指令已过期，请检查网络");
                        return http(method, path, body, requestHost, requestToken, requestRoute, null, webAudio || webModels, modelPin);
                    }); break;
                }
                case "wifiInfo":
                    answer(r, wifiNetwork.info(cleanHost(r.optString("host", ""), true)), null); break;
                case "openWifiSettings": startActivity(new Intent(Settings.ACTION_WIFI_SETTINGS)); answer(r, DuckBle.obj("ok", true), null); break;
                case "saveSettings":
                    getPreferences(MODE_PRIVATE).edit().putString("settings-" + serial, r.getJSONObject("value").toString()).apply();
                    answer(r, DuckBle.obj("ok", true), null); break;
                case "loadSettings": answer(r, new JSONObject(getPreferences(MODE_PRIVATE).getString("settings-" + serial, "{}")), null); break;
                case "appInfo": answer(r, DuckBle.obj("name", "MicroDuck", "version", "0.1.41", "android", Build.VERSION.RELEASE), null); break;
                case "pickUpload": {
                    if (uploadRequest != null) throw new IllegalStateException("已有文件正在选择或上传");
                    String kind = r.getString("kind");
                    validateUploadTarget(kind, r.optString("replace_id", ""), r.optString("tag", ""));
                    if (!foreground || host.isEmpty() || route == null || connectionMode.isEmpty()) throw new IllegalStateException("请先连接鸭子");
                    if (!connectionMode.equals("web") && token.isEmpty()) throw new IllegalStateException("该功能需要连接鸭子的增强服务");
                    if (kind.equals("model") && connectionMode.equals("web")) modelWritePin(r.optString("modelPin", ""));
                    uploadRequest = new UploadRequest(r, host, token, connectionMode, connectionEpoch, route);
                    Intent picker = new Intent(Intent.ACTION_OPEN_DOCUMENT).addCategory(Intent.CATEGORY_OPENABLE).setType(r.getString("kind").equals("audio") ? "audio/*" : "*/*");
                    try { startActivityForResult(picker, FILE_PICK); }
                    catch (Exception error) { uploadRequest = null; throw error; }
                    break;
                }
                default: throw new IllegalArgumentException("未知客户端操作：" + op);
            }
        } catch (Exception e) { answer(r, null, e); }
    }
    private boolean permissions(JSONObject request, String op) {
        List<String> needed = new ArrayList<>();
        if (op.equals("wifiInfo") || Build.VERSION.SDK_INT < 31) {
            needed.add(Manifest.permission.ACCESS_COARSE_LOCATION);
            needed.add(Manifest.permission.ACCESS_FINE_LOCATION);
        }
        if (!op.equals("wifiInfo") && Build.VERSION.SDK_INT >= 31) {
            needed.add(Manifest.permission.BLUETOOTH_SCAN);
            needed.add(Manifest.permission.BLUETOOTH_CONNECT);
        }
        needed.removeIf(p -> checkSelfPermission(p) == PackageManager.PERMISSION_GRANTED);
        if (needed.isEmpty()) return true;
        if (permissionRequest != null || speechPermissionPending) { answer(request, null, new IllegalStateException("请先完成系统权限选择")); return false; }
        permissionRequest = request;
        requestPermissions(needed.toArray(new String[0]), PERMISSIONS);
        return false;
    }
    @Override public void onRequestPermissionsResult(int code, String[] permissions, int[] granted) {
        super.onRequestPermissionsResult(code, permissions, granted);
        if (code == SPEECH_PERMISSION) {
            speechPermissionPending = false;
            // A permission dialog can pause the activity; never resume a queued voice command.
            return;
        }
        if (code != PERMISSIONS || permissionRequest == null) return;
        JSONObject request = permissionRequest; permissionRequest = null;
        boolean allowed = granted.length > 0;
        for (int result : granted) allowed &= result == PackageManager.PERMISSION_GRANTED;
        if (allowed) dispatch(request);
        else answer(request, null, new IllegalStateException("权限未授予，可在系统设置中开启；Wi-Fi 名称也可手动填写"));
    }
    static String cleanHost(String input, boolean allowEmpty) {
        if (input == null || input.isEmpty() || input.equals("null")) {
            if (allowEmpty) return "";
            throw new IllegalArgumentException("鸭子尚未获取 Wi-Fi 地址");
        }
        String value = input.split("/")[0];
        if (!value.matches("(?:[0-9]{1,3}\\.){3}[0-9]{1,3}")) throw new IllegalArgumentException("需要鸭子的 IPv4 地址");
        String[] parts = value.split("\\.");
        for (String part : parts) if (Integer.parseInt(part) > 255) throw new IllegalArgumentException("IPv4 地址无效");
        int first = Integer.parseInt(parts[0]);
        if (first == 0 || first >= 224) throw new IllegalArgumentException("鸭子的网络地址不可用");
        return value;
    }
    private JSONObject http(String method, String path, JSONObject body, String target, String auth, WifiNetwork.Route selectedRoute) throws Exception {
        return http(method, path, body, target, auth, selectedRoute, null);
    }
    private JSONObject http(String method, String path, JSONObject body, String target, String auth, WifiNetwork.Route selectedRoute, byte[] upload) throws Exception {
        return http(method, path, body, target, auth, selectedRoute, upload, false, "");
    }
    private JSONObject http(String method, String path, JSONObject body, String target, String auth, WifiNetwork.Route selectedRoute, byte[] upload, boolean webLibrary, String modelPin) throws Exception {
        target = cleanHost(target, false);
        boolean diagnostics = path.equals("/api/diagnostics") && method.equals("GET");
        boolean webModels = webLibrary && path.startsWith("/api/models");
        boolean modelRequest = path.startsWith("/api/models");
        if (webModels) validateModelLibraryRequest("web", method, path);
        else if (webLibrary) validateAudioLibraryRequest("web", method, path);
        if (!diagnostics && !webLibrary && !path.equals("/api/session") && auth.isEmpty()) throw new IllegalStateException("请先连接鸭子的板端配套服务");
        if (selectedRoute == null) throw new IOException("尚未选择到目标 " + target + " 的网络路径，请重新连接");
        URL url = new URL("http://" + target + (diagnostics || webLibrary ? ":8080" : ":8081") + path);
        String operation = webModels ? "模型库" : webLibrary ? "音频库" : diagnostics ? "硬件诊断" : "增强服务";
        HttpURLConnection connection;
        try { connection = selectedRoute.open(url); }
        catch (Exception error) {
            if (modelRequest) throw new IOException("无法连接模型服务，请检查鸭子连接。", error);
            throw selectedRoute.failure(operation + "网络连接", url.toString(), error);
        }
        connection.setConnectTimeout(5000);
        connection.setReadTimeout(diagnostics ? 3000 : webModels && method.equals("GET") ? 18000
                : webLibrary && method.equals("GET") ? 5000
                : modelRequest && method.equals("POST") ? 210000 : path.equals("/api/control") ? 1500 : 30000);
        connection.setInstanceFollowRedirects(false);
        connection.setRequestMethod(method);
        connection.setRequestProperty("Accept", "application/json");
        if (!auth.isEmpty() && !diagnostics && !webLibrary) connection.setRequestProperty("Authorization", "Bearer " + auth);
        if (webModels && !method.equals("GET")) connection.setRequestProperty("X-Duck-Pin", modelWritePin(modelPin));
        try {
            if (body != null && !method.equals("GET")) {
                String json = body.toString();
                byte[] bytes = (upload == null ? json : json.substring(0, json.length() - 1) + ",\"data_base64\":\"").getBytes(StandardCharsets.UTF_8);
                connection.setDoOutput(true);
                connection.setRequestProperty("Content-Type", "application/json; charset=utf-8");
                connection.setFixedLengthStreamingMode((long)bytes.length + (upload == null ? 0 : ((upload.length + 2L) / 3) * 4 + 2));
                try (OutputStream out = connection.getOutputStream()) {
                    out.write(bytes);
                    if (upload != null) {
                        // Stream the base64 to avoid several full-size copies of a 32 MiB model.
                        try (android.util.Base64OutputStream encoder = new android.util.Base64OutputStream(out, android.util.Base64.NO_WRAP | android.util.Base64.NO_CLOSE)) { encoder.write(upload); }
                        out.write(new byte[]{'"', '}'});
                    }
                }
            }
            int status = connection.getResponseCode();
            if (webModels && status == 401) throw new IOException("模型写入 PIN 错误，请在模型管理中填写这只鸭子的 6 位 PIN。");
            if (webModels && status == 429) throw new IOException("模型写入请求过于频繁，请稍后重试。");
            if (webLibrary && (status == 404 || status == 405 || status == 501) && method.equals("GET"))
                return DuckBle.obj("supported", false, "error", webModels ? "当前鸭子软件不支持 8080 模型管理，请更新鸭子软件，或连接已安装的 8081 扩展服务。" : "当前板端不支持自定义音频，请安装新版板端运行时");
            if (diagnostics && (status == 404 || status == 405 || status == 501)) return DuckBle.obj("supported", false, "error", "当前鸭子软件不支持硬件诊断，请更新鸭子软件（HTTP " + status + "）");
            InputStream stream = status >= 400 ? connection.getErrorStream() : connection.getInputStream();
            if (stream == null) throw new IOException("板端服务无响应（HTTP " + status + "）");
            JSONObject result = new JSONObject(new String(readBounded(stream, 2 * 1024 * 1024), StandardCharsets.UTF_8));
            if (status < 200 || status >= 300 || !result.optBoolean("ok", true)) throw new IOException(result.optString("error", "板端请求失败（HTTP " + status + "）"));
            if (path.equals("/api/status")) {
                final String responseHost = target;
                onMain(() -> {
                    if (responseHost.equals(host) && auth.equals(token) && !result.isNull("serial") && !result.optString("serial").isEmpty()) serial = result.getString("serial");
                    return null;
                });
            }
            return result;
        } catch (Exception error) {
            if (modelRequest) {
                if (error instanceof java.net.SocketTimeoutException)
                    throw new IOException("模型服务响应超时，请刷新确认结果。", error);
                if (error instanceof java.net.SocketException || error instanceof java.net.UnknownHostException)
                    throw new IOException("模型服务连接已断开，请重新连接后刷新。", error);
                throw error;
            }
            throw selectedRoute.failure(operation + "请求 " + path, url.toString(), error);
        } finally { connection.disconnect(); }
    }
    @Override protected void onActivityResult(int request, int result, Intent data) {
        super.onActivityResult(request, result, data);
        if (request != FILE_PICK || uploadRequest == null) return;
        final UploadRequest upload = uploadRequest;
        if (result != RESULT_OK || data == null || data.getData() == null) {
            uploadRequest = null; selectedUpload = null; answer(upload.request, null, new IllegalStateException("已取消选择文件")); return;
        }
        // onActivityResult normally precedes onResume after the system picker.
        selectedUpload = data.getData();
        if (foreground) startSelectedUpload();
    }
    private void startSelectedUpload() {
        final UploadRequest upload = uploadRequest;
        final Uri uri = selectedUpload;
        if (upload == null || uri == null) return;
        selectedUpload = null;
        final JSONObject r = upload.request;
        work(network, r, () -> {
            try {
                checkUpload(upload);
                String name = "upload";
                try (Cursor cursor = getContentResolver().query(uri, new String[]{OpenableColumns.DISPLAY_NAME}, null, null, null)) {
                    if (cursor != null && cursor.moveToFirst()) name = cursor.getString(0);
                }
                boolean audio = r.getString("kind").equals("audio");
                if (!audio) {
                    String lowerName = name == null ? "" : name.toLowerCase(Locale.ROOT);
                    if (!lowerName.endsWith(".onnx") && !lowerName.endsWith(".espdl")) {
                        throw new IllegalArgumentException("请选择 .onnx 或 .espdl 模型文件");
                    }
                }
                byte[] bytes = audio ? AudioDecoder.wav(this, uri) : readBounded(getContentResolver().openInputStream(uri), 32 * 1024 * 1024);
                if (audio) name = name.replaceFirst("\\.[^.]+$", "") + ".wav";
                JSONObject body = DuckBle.obj("name", name);
                if (audio) {
                    if (r.has("replace_id")) body.put("replace_id", r.getString("replace_id"));
                    if (r.has("tag")) body.put("tag", r.getString("tag"));
                }
                if (!audio) {
                    body.put("slot", r.getString("slot"));
                    // Only older servers require the training field.
                    if (!r.optString("training", "").isEmpty())
                        body.put("contract", DuckBle.obj("obs", 61, "actions", 14, "training", r.get("training")));
                }
                checkUpload(upload);
                return http("POST", audio ? "/api/audio" : "/api/models", body, upload.host, upload.token, upload.route, bytes, upload.mode.equals("web"), r.optString("modelPin", ""));
            } finally { if (uploadRequest == upload) uploadRequest = null; }
        });
    }
    private void checkUpload(UploadRequest upload) {
        validateUploadSession(foreground && !isDestroyed(), upload.generation, connectionEpoch, upload.mode, connectionMode);
        if (uploadRequest != upload || route != upload.route || !host.equals(upload.host) || !token.equals(upload.token)) throw new IllegalStateException("连接已变化，已取消上传，请重新选择文件");
    }
    static void validateUploadSession(boolean foreground, int queued, int current, String queuedMode, String currentMode) {
        if (!foreground || queued != current || !queuedMode.equals(currentMode)) throw new IllegalStateException("连接或前台状态已变化，已取消上传，请重新选择文件");
    }
    static void validateUploadTarget(String kind, String id, String tag) {
        if (!Arrays.asList("audio", "model").contains(kind)) throw new IllegalArgumentException("上传类型无效");
        if ((!id.isEmpty() && !id.matches("[0-9a-f]{24}")) || (!tag.isEmpty() && !Arrays.asList("alarm", "greet", "inquire", "peck", "chirp", "coo", "laugh", "wheee").contains(tag))
                || (!id.isEmpty() && !tag.isEmpty()) || (!kind.equals("audio") && (!id.isEmpty() || !tag.isEmpty()))) throw new IllegalArgumentException("音频替换目标无效");
    }
    static void validateAudioLibraryRequest(String mode, String method, String path) {
        boolean valid = path.equals("/api/audio") && Arrays.asList("GET", "POST").contains(method)
                || method.equals("DELETE") && path.matches("/api/audio/(?:[0-9a-f]{24}|overrides/(?:alarm|greet|inquire|peck|chirp|coo|laugh|wheee))");
        if (!mode.equals("web") || !valid) throw new IllegalArgumentException("音频库接口无效");
    }
    static void validateModelLibraryRequest(String mode, String method, String path) {
        boolean valid = path.equals("/api/models") && Arrays.asList("GET", "POST").contains(method)
                || method.equals("POST") && path.equals("/api/models/apply")
                || method.equals("DELETE") && path.matches("/api/models/[0-9a-f]{24}");
        if (!mode.equals("web") || !valid) throw new IllegalArgumentException("模型库接口无效");
    }
    static String modelWritePin(String pin) {
        if (pin.isEmpty()) return "000000";
        if (!pin.matches("[0-9]{6}")) throw new IllegalArgumentException("模型写入 PIN 必须为 6 位数字");
        return pin;
    }
    static byte[] readBounded(InputStream input, int maximum) throws IOException {
        if (input == null) throw new IOException("无法读取文件");
        try (InputStream in = input; ByteArrayOutputStream out = new ByteArrayOutputStream()) {
            byte[] buffer = new byte[16384]; int n;
            while ((n = in.read(buffer)) != -1) {
                if (out.size() + n > maximum) throw new IOException("文件超过大小限制");
                out.write(buffer, 0, n);
            }
            return out.toByteArray();
        }
    }
    private void trackManual(JSONObject command) {
        String kind = command.optString("kind");
        if (kind.equals("manual")) manualHeld = command.optDouble("vx", 0) != 0 || command.optDouble("vy", 0) != 0 || command.optDouble("vyaw", 0) != 0;
        else if (Arrays.asList("release", "stop", "relax", "enable", "init", "action", "mode").contains(kind)) manualHeld = false;
    }
    private void release() {
        motionEpoch++;
        // Leaving the phone must not cancel an independently running board voice command.
        if (!manualHeld) return;
        manualHeld = false;
        final String target = host, auth = token;
        final WifiNetwork.Route selectedRoute = route;
        final long sequence = controlSequence.incrementAndGet();
        if (target.isEmpty() || auth.isEmpty()) return;
        motion.execute(() -> { try { http("POST", "/api/control", DuckBle.obj("kind", "release", "seq", sequence), target, auth, selectedRoute); } catch (Exception ignored) { } });
    }
    private void checkPhoneSession(String session) {
        if (!session.isEmpty() && (!session.matches("[A-Za-z0-9_-]{1,80}") || !session.equals(phoneControlSession)))
            throw new IllegalStateException("语音控制已取消，旧指令不会继续执行");
    }
    static void validateQueuedWrite(boolean stopOnly, boolean foreground, int queuedConnection, int currentConnection,
        int queuedMotion, int currentMotion, String phoneSession, String currentPhoneSession) {
        if (!stopOnly && (!foreground || queuedConnection != currentConnection || queuedMotion != currentMotion
            || !phoneSession.isEmpty() && !phoneSession.equals(currentPhoneSession)))
            throw new IllegalStateException("控制会话或前台状态已变化，旧请求已取消");
    }
    private void cancelPhoneSpeech(String reason) { phoneControlSession = ""; if (phoneSpeech != null) phoneSpeech.cancel(null, reason); }
    @Override protected void onPause() { foreground = false; cancelPhoneSpeech("APP 已离开前台，已取消本次语音；返回后请重新按住说话"); event(DuckBle.obj("type", "pause")); release(); ble.cancelScan(); super.onPause(); }
    @Override protected void onResume() { super.onResume(); foreground = true; if (web != null) event(DuckBle.obj("type", "resume")); startSelectedUpload(); }
    @Override protected void onDestroy() {
        cancelPhoneSpeech("客户端已关闭，已取消本次语音");
        if (phoneSpeech != null) phoneSpeech.close();
        release(); connectionEpoch++; wifiNetwork.close(); route = null; ble.stopScan(); ble.disconnect();
        web.removeJavascriptInterface("DuckNative"); web.destroy();
        bluetooth.shutdownNow(); motion.shutdown(); network.shutdown();
        super.onDestroy();
    }
    @Override public void onBackPressed() { web.evaluateJavascript("window.duckNativeEvent&&window.duckNativeEvent({type:'back'})", null); }
}
