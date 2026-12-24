package cn.microduck.controller;

import android.content.Context;
import android.net.ConnectivityManager;
import android.net.LinkAddress;
import android.net.LinkProperties;
import android.net.Network;
import android.net.NetworkCapabilities;
import android.net.NetworkInfo;
import android.net.NetworkRequest;
import android.net.wifi.WifiInfo;
import android.net.wifi.WifiManager;
import android.os.Build;
import android.os.Handler;
import org.json.JSONObject;
import java.io.IOException;
import java.net.ConnectException;
import java.net.DatagramSocket;
import java.net.HttpURLConnection;
import java.net.Inet4Address;
import java.net.InetAddress;
import java.net.InterfaceAddress;
import java.net.NetworkInterface;
import java.net.Proxy;
import java.net.SocketException;
import java.net.SocketTimeoutException;
import java.net.URL;
import java.util.ArrayList;
import java.util.Enumeration;
import java.util.List;
import java.util.Objects;

/** Keeps HTTP and newly created WebView sockets on the same existing local network. */
final class WifiNetwork {
    interface Lost { void lost(int generation, String target, String reason); }
    final class Route {
        final int generation;
        final Network network;
        final NetworkBinding.Candidate<Network> hotspot;
        final String transport, ssid, ip4, target;
        Route(int generation, NetworkBinding.Candidate<Network> candidate, String target) {
            this.generation = generation; this.target = target;
            this.network = candidate == null ? null : candidate.network;
            this.hotspot = candidate != null && candidate.hotspotInterface != null ? candidate : null;
            this.transport = candidate == null ? "loopback" : candidate.transport();
            this.ssid = candidate == null ? "" : candidate.ssid;
            this.ip4 = candidate == null ? "" : candidate.ip4;
        }
        HttpURLConnection open(URL url) throws IOException {
            if (!target.equals(url.getHost())) throw new IOException("网络连接目标已变化，请重新连接 " + target);
            if (hotspot != null) {
                if (!hotspotAvailable()) throw new IOException("本机热点已关闭或地址已变化，请重新连接");
                // Check the kernel's source address without sending a packet.
                try (DatagramSocket probe = new DatagramSocket()) {
                    probe.connect(InetAddress.getByName(target), url.getPort());
                    if (!ip4.equals(probe.getLocalAddress().getHostAddress())) throw new IOException("系统未通过本机热点到达鸭子，请检查热点和鸭子 IP");
                }
                return (HttpURLConnection)url.openConnection(Proxy.NO_PROXY);
            }
            return (HttpURLConnection)(network == null ? url.openConnection() : network.openConnection(url));
        }
        boolean hotspotAvailable() {
            try {
                NetworkInterface net = NetworkInterface.getByName(hotspot.hotspotInterface);
                if (net == null || !net.isUp()) return false;
                for (InterfaceAddress address : net.getInterfaceAddresses())
                    if (ip4.equals(address.getAddress().getHostAddress()) && hotspot.prefix == address.getNetworkPrefixLength()) return true;
            } catch (SocketException | SecurityException ignored) { }
            return false;
        }
        JSONObject info() { return DuckBle.obj("transport", transport, "ssid", ssid, "ip4", ip4, "target", target, "connected", true); }
        String describe() { return label(transport) + (ssid.isEmpty() ? "" : "「" + ssid + "」") + (ip4.isEmpty() ? "" : " / " + ip4); }
        IOException failure(String phase, String url, Throwable error) {
            return new IOException("目标 " + url + "，阶段：" + phase + "，路由：" + describe() + "。" + detail(error), error);
        }
    }

    private final ConnectivityManager connectivity;
    private final WifiManager wifi;
    private final Handler handler;
    private final Lost listener;
    private final NetworkBinding<Network> binding;
    private Route current;
    private boolean watching;
    private Runnable hotspotCheck;
    private ConnectivityManager.NetworkCallback changes, defaultChanges;

    WifiNetwork(Context context, Handler handler, Lost listener) {
        connectivity = (ConnectivityManager)context.getSystemService(Context.CONNECTIVITY_SERVICE);
        wifi = (WifiManager)context.getApplicationContext().getSystemService(Context.WIFI_SERVICE);
        this.handler = handler; this.listener = listener;
        binding = new NetworkBinding<>(new NetworkBinding.Binder<Network>() {
            public Network bound() { return connectivity.getBoundNetworkForProcess(); }
            public boolean bind(Network network) { return connectivity.bindProcessToNetwork(network); }
        });
    }

    Route acquire(int generation, String target) throws IOException {
        Route attempted = null;
        try {
            if (connectivity == null) throw new IOException("系统未提供网络管理能力，无法连接 " + target);
            NetworkBinding.Candidate<Network> candidate = target.startsWith("127.") ? null
                : NetworkBinding.select(candidates(), connectivity.getActiveNetwork(), target, emulator());
            Route route = new Route(generation, candidate, target);
            attempted = route;
            // A VPN remains the system default. Never bind to its physical Wi-Fi underneath it.
            Network processNetwork = candidate != null && !candidate.vpn ? candidate.network : null;
            stopWatching();
            if (!binding.replace(generation, processNetwork)) throw new IOException("系统未能选择路由，网络可能已断开");
            current = route;
            if (candidate != null) watch(route);
            return route;
        } catch (Exception error) {
            if (current != null) release(current.generation);
            else binding.release(generation);
            throw new IOException("目标 " + target + "，阶段：网络路由选择" + (attempted == null ? "" : "，路由：" + attempted.describe()) + "。" + detail(error), error);
        }
    }

    boolean isCurrent(Route route, int generation) { return current == route && route.generation == generation; }
    boolean release(int generation) {
        if (current == null || current.generation != generation) return false;
        current = null;
        try { binding.release(generation); }
        finally { stopWatching(); }
        return true;
    }
    void clear() { if (current != null) release(current.generation); }
    void close() {
        clear();
        stopWatching();
    }
    private void stopWatching() {
        if (hotspotCheck != null) {
            handler.removeCallbacks(hotspotCheck);
            hotspotCheck = null;
        }
        if (watching) {
            connectivity.unregisterNetworkCallback(changes);
            connectivity.unregisterNetworkCallback(defaultChanges);
            watching = false;
        }
    }

    JSONObject info(String target) {
        try {
            List<NetworkBinding.Candidate<Network>> values = candidates();
            Network active = connectivity == null ? null : connectivity.getActiveNetwork();
            NetworkBinding.Candidate<Network> chosen = NetworkBinding.preferred(values, active, target);
            if (chosen == null && active != null) for (NetworkBinding.Candidate<Network> value : values) if (active.equals(value.network)) { chosen = value; break; }
            String ssid = chosen == null ? "" : chosen.ssid;
            String transport = chosen == null ? "unknown" : chosen.transport();
            if (chosen != null && transport.equals("unknown")) {
                NetworkCapabilities cap = connectivity.getNetworkCapabilities(chosen.network);
                if (cap != null && cap.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR)) transport = "cellular";
            }
            JSONObject result = DuckBle.obj("ssid", ssid, "ip4", chosen == null ? "" : chosen.ip4,
                "connected", chosen != null && chosen.connected, "transport", transport, "target", target);
            if (transport.equals("hotspot")) result.put("reason", "请保持本机热点开启，配网时手动填写热点名称");
            else if (ssid.isEmpty()) result.put("reason", "系统未提供 Wi-Fi 名称；可能缺少位置权限或位置服务未开启，可手动填写");
            return result;
        } catch (Exception error) {
            return DuckBle.obj("ssid", "", "ip4", "", "connected", false, "transport", "unknown", "reason", "暂时无法读取手机网络信息。" + detail(error));
        }
    }

    private List<NetworkBinding.Candidate<Network>> candidates() {
        List<NetworkBinding.Candidate<Network>> result = new ArrayList<>();
        if (connectivity == null) return result;
        Network[] networks = connectivity.getAllNetworks();
        List<String> managed = new ArrayList<>();
        int wifiCount = 0;
        for (Network network : networks) {
            NetworkCapabilities cap = connectivity.getNetworkCapabilities(network);
            if (cap != null && cap.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) && !cap.hasTransport(NetworkCapabilities.TRANSPORT_VPN)) wifiCount++;
        }
        for (Network network : networks) {
            NetworkCapabilities cap = connectivity.getNetworkCapabilities(network);
            if (cap == null) continue;
            boolean isWifi = cap.hasTransport(NetworkCapabilities.TRANSPORT_WIFI), vpn = cap.hasTransport(NetworkCapabilities.TRANSPORT_VPN);
            String ip4 = ""; int prefix = 0;
            LinkProperties properties = connectivity.getLinkProperties(network);
            if (properties != null) managed.add(properties.getInterfaceName());
            if (properties != null) for (LinkAddress address : properties.getLinkAddresses()) if (address.getAddress() instanceof Inet4Address) {
                ip4 = address.getAddress().getHostAddress(); prefix = address.getPrefixLength(); break;
            }
            NetworkInfo info = connectivity.getNetworkInfo(network);
            String ssid = "";
            try {
                WifiInfo value = Build.VERSION.SDK_INT >= 29 && cap.getTransportInfo() instanceof WifiInfo ? (WifiInfo)cap.getTransportInfo() : null;
                if (value != null) ssid = cleanSsid(value.getSSID());
                if (ssid.isEmpty() && isWifi && !vpn && wifiCount == 1 && wifi != null) {
                    value = wifi.getConnectionInfo();
                    if (value != null) ssid = cleanSsid(value.getSSID());
                }
            } catch (SecurityException ignored) { }
            result.add(new NetworkBinding.Candidate<>(network, isWifi, vpn, cap.hasTransport(NetworkCapabilities.TRANSPORT_ETHERNET),
                info != null && info.isConnected(), ssid, ip4, prefix));
        }
        // SoftAP is a downstream interface, usually absent from ConnectivityManager.
        try {
            Enumeration<NetworkInterface> interfaces = NetworkInterface.getNetworkInterfaces();
            while (interfaces != null && interfaces.hasMoreElements()) {
                NetworkInterface net = interfaces.nextElement();
                String name = net.getName();
                if (managed.contains(name) || !name.matches("(?:ap_br_)?(?:wlan|swlan|softap|ap|sap|wifi)[0-9]+(?:_ap)?")) continue;
                if (!net.isUp() || net.isLoopback() || net.isPointToPoint()) continue;
                for (InterfaceAddress address : net.getInterfaceAddresses()) {
                    InetAddress local = address.getAddress();
                    int prefix = address.getNetworkPrefixLength();
                    if (local instanceof Inet4Address && local.isSiteLocalAddress() && prefix >= 8 && prefix <= 30)
                        result.add(new NetworkBinding.Candidate<>(name, local.getHostAddress(), prefix));
                }
            }
        } catch (SocketException | SecurityException ignored) { }
        return result;
    }

    private void watch(final Route observed) {
        changes = new ConnectivityManager.NetworkCallback() {
            @Override public void onLost(Network network) { if (network.equals(observed.network)) lost(observed, "所选网络已断开，请重新连接"); }
            @Override public void onCapabilitiesChanged(Network network, NetworkCapabilities capabilities) {
                if (observed.transport.equals("wifi") && network.equals(observed.network)
                    && (!capabilities.hasTransport(NetworkCapabilities.TRANSPORT_WIFI) || capabilities.hasTransport(NetworkCapabilities.TRANSPORT_VPN))) lost(observed, "所选 Wi-Fi 路径已变化，请重新连接");
            }
        };
        defaultChanges = new ConnectivityManager.NetworkCallback() {
            @Override public void onAvailable(Network network) { defaultChanged(observed, network, connectivity.getNetworkCapabilities(network)); }
            @Override public void onCapabilitiesChanged(Network network, NetworkCapabilities capabilities) { defaultChanged(observed, network, capabilities); }
        };
        connectivity.registerNetworkCallback(new NetworkRequest.Builder().clearCapabilities().build(), changes, handler);
        try { connectivity.registerDefaultNetworkCallback(defaultChanges, handler); }
        catch (RuntimeException error) { connectivity.unregisterNetworkCallback(changes); throw error; }
        watching = true;
        if (observed.hotspot != null) {
            hotspotCheck = new Runnable() {
                public void run() {
                    if (current != observed) return;
                    if (!observed.hotspotAvailable()) lost(observed, "本机热点已关闭或地址已变化，请重新连接");
                    else handler.postDelayed(this, 2000);
                }
            };
            handler.postDelayed(hotspotCheck, 2000);
        }
    }
    private void lost(Route route, String reason) {
        if (route == null || current != route) return;
        release(route.generation);
        listener.lost(route.generation, route.target, "目标 " + route.target + "，路由：" + route.describe() + "。" + reason);
    }
    private void defaultChanged(Route route, Network network, NetworkCapabilities capabilities) {
        if (current != route) return;
        if (route.transport.equals("vpn") && !route.network.equals(network)) lost(route, "系统默认网络已变化，请重新连接");
        else if (!route.transport.equals("vpn") && capabilities != null && capabilities.hasTransport(NetworkCapabilities.TRANSPORT_VPN)) {
            lost(route, "系统已启用 VPN，已恢复系统路由；请重新连接以使用 VPN 路径");
        }
    }

    private static String cleanSsid(String value) {
        if (value == null || value.equals("<unknown ssid>")) return "";
        return value.startsWith("\"") && value.endsWith("\"") ? value.substring(1, value.length() - 1) : value;
    }
    private static boolean emulator() { return Build.FINGERPRINT.startsWith("generic") || Build.FINGERPRINT.startsWith("google/sdk_gphone") || Build.MODEL.contains("sdk_gphone") || Build.MODEL.contains("Android SDK built for"); }
    private static String label(String transport) {
        if (transport.equals("wifi")) return "Wi-Fi";
        if (transport.equals("hotspot")) return "本机热点";
        if (transport.equals("vpn")) return "系统 VPN";
        if (transport.equals("ethernet")) return "模拟器以太网";
        if (transport.equals("loopback")) return "本机回环";
        return "系统默认网络";
    }
    static String detail(Throwable error) {
        if (error instanceof SecurityException) return "系统网络权限或 VPN 策略限制了此操作";
        if (error instanceof SocketTimeoutException) return "连接超时";
        if (error instanceof ConnectException) return "目标拒绝连接或当前网络无法到达";
        String message = error.getMessage();
        return message != null && message.matches("(?s).*[\\u4e00-\\u9fff].*") ? message : "当前网络路径无法访问目标";
    }
}

/** Android-independent selection and ownership rules, exercised with fake networks. */
final class NetworkBinding<N> {
    interface Binder<N> { N bound(); boolean bind(N network); }
    static final class Candidate<N> {
        final N network; final boolean wifi, vpn, ethernet, connected;
        final String ssid, ip4, hotspotInterface; final int prefix;
        Candidate(N network, boolean wifi, boolean vpn, boolean ethernet, boolean connected, String ssid, String ip4, int prefix) {
            this.network = network; this.wifi = wifi; this.vpn = vpn; this.ethernet = ethernet; this.connected = connected;
            this.ssid = ssid; this.ip4 = ip4; this.prefix = prefix; this.hotspotInterface = null;
        }
        Candidate(String hotspotInterface, String ip4, int prefix) {
            this.network = null; this.wifi = this.vpn = this.ethernet = false; this.connected = true;
            this.ssid = ""; this.ip4 = ip4; this.prefix = prefix; this.hotspotInterface = hotspotInterface;
        }
        String transport() { return vpn ? "vpn" : hotspotInterface != null ? "hotspot" : wifi ? "wifi" : ethernet ? "ethernet" : "unknown"; }
    }
    static <N> Candidate<N> preferred(List<Candidate<N>> values, N active, String target) {
        for (Candidate<N> value : values) if (value.connected && value.vpn && Objects.equals(value.network, active)) return value;
        Candidate<N> selected = null; int best = -1;
        for (Candidate<N> value : values) if (value.connected && !value.vpn && (value.wifi || value.hotspotInterface != null)) {
            boolean hotspot = value.hotspotInterface != null;
            boolean match = subnet(value.ip4, target, value.prefix, hotspot);
            if (hotspot && !target.isEmpty() && !match) continue;
            int score = match ? 100 + value.prefix : hotspot ? 0 : Objects.equals(value.network, active) ? 2 : 1;
            if (score > best) { best = score; selected = value; }
        }
        return selected;
    }
    static <N> Candidate<N> select(List<Candidate<N>> values, N active, String target, boolean emulator) throws IOException {
        Candidate<N> selected = preferred(values, active, target);
        if (selected != null) return selected;
        if (emulator) for (Candidate<N> value : values) if (value.connected && value.ethernet && !value.vpn && Objects.equals(value.network, active)) return value;
        throw new IOException("未找到可用的 Wi-Fi 或匹配的本机热点，请检查鸭子当前 IP " + target);
    }
    private static boolean subnet(String a, String b, int prefix, boolean hotspot) {
        if (a.isEmpty() || prefix < 1 || prefix > 32) return false;
        String[] left = a.split("\\."), right = b.split("\\.");
        if (left.length != 4 || right.length != 4) return false;
        long x = 0, y = 0;
        for (int i = 0; i < 4; i++) { x = (x << 8) | Integer.parseInt(left[i]); y = (y << 8) | Integer.parseInt(right[i]); }
        long mask = (0xffffffffL << (32 - prefix)) & 0xffffffffL;
        if (hotspot && (x == y || y == (x & mask) || y == (x | (0xffffffffL ^ mask)))) return false;
        return (x & mask) == (y & mask);
    }
    private final Binder<N> binder;
    private N selected, previous;
    private int generation = -1;
    private boolean changed;
    NetworkBinding(Binder<N> binder) { this.binder = binder; }
    boolean replace(int generation, N network) {
        // Reconnecting on the same Wi-Fi must not briefly bind sockets to cellular/default.
        if (this.generation >= 0 && Objects.equals(selected, network) && Objects.equals(binder.bound(), selected)) {
            this.generation = generation;
            return true;
        }
        release(this.generation);
        N before = binder.bound();
        if (!Objects.equals(before, network) && !binder.bind(network)) return false;
        this.generation = generation; selected = network; previous = before; changed = !Objects.equals(before, network);
        return true;
    }
    boolean release(int generation) {
        if (generation < 0 || generation != this.generation) return false;
        try {
            if (changed && Objects.equals(binder.bound(), selected)) {
                try { if (!binder.bind(previous)) binder.bind(null); }
                catch (RuntimeException error) { try { binder.bind(null); } catch (RuntimeException ignored) { } throw error; }
            }
        } finally { this.generation = -1; changed = false; selected = null; previous = null; }
        return true;
    }
}
