package cn.microduck.controller;

import android.bluetooth.*;
import android.bluetooth.le.*;
import android.content.Context;
import android.os.Handler;
import android.os.Looper;
import android.os.ParcelUuid;
import org.json.*;
import java.io.ByteArrayOutputStream;
import java.nio.charset.StandardCharsets;
import java.util.*;
import java.util.concurrent.*;
import java.util.concurrent.atomic.AtomicInteger;

/** One subscribed NDJSON pipe. All GATT writes are serialized and acknowledged. */
final class DuckBle {
    static final UUID SERVICE = UUID.fromString("6f5d2a10-3b47-4c8e-9a1f-2d7e8c4b6019");
    static final UUID RPC = UUID.fromString("6f5d2a11-3b47-4c8e-9a1f-2d7e8c4b6019");
    private static final UUID CCC = UUID.fromString("00002902-0000-1000-8000-00805f9b34fb");
    interface Events { void send(JSONObject event); }
    private final Context context;
    private final Events events;
    private final Handler main = new Handler(Looper.getMainLooper());
    private final Map<String, JSONObject> discovered = new HashMap<>();
    private final Map<String, CompletableFuture<JSONObject>> replies = new ConcurrentHashMap<>();
    private final AtomicInteger sequence = new AtomicInteger();
    private final ByteArrayOutputStream incoming = new ByteArrayOutputStream();
    private BluetoothLeScanner scanner;
    private ScanCallback scanning;
    private volatile BluetoothGatt gatt;
    private volatile BluetoothGattCharacteristic characteristic;
    private volatile CompletableFuture<Void> ready;
    private volatile CompletableFuture<Void> write;
    private volatile int mtu = 23;
    private String knownAddress = "";

    DuckBle(Context context, Events events) { this.context = context; this.events = events; }
    static JSONObject obj(Object... values) {
        JSONObject result = new JSONObject();
        try { for (int i = 0; i < values.length; i += 2) result.put((String)values[i], values[i+1]); }
        catch (JSONException e) { throw new IllegalArgumentException(e); }
        return result;
    }
    private BluetoothAdapter adapter() {
        BluetoothManager manager = (BluetoothManager)context.getSystemService(Context.BLUETOOTH_SERVICE);
        BluetoothAdapter a = manager == null ? null : manager.getAdapter();
        if (a == null || !a.isEnabled()) throw new IllegalStateException("请先开启手机蓝牙");
        return a;
    }
    void scan(String known) {
        stopScan();
        knownAddress = known;
        discovered.clear();
        scanner = adapter().getBluetoothLeScanner();
        if (scanner == null) throw new IllegalStateException("此手机无法扫描 BLE");
        scanning = new ScanCallback() {
            @Override public void onScanResult(int type, ScanResult result) {
                main.post(() -> found(this, result));
            }
            @Override public void onBatchScanResults(List<ScanResult> results) {
                main.post(() -> { for (ScanResult r : results) found(this, r); });
            }
            @Override public void onScanFailed(int code) {
                main.post(() -> {
                    if (scanning != this) return;
                    stopScan();
                    events.send(obj("type", "scanDone", "devices", new JSONArray(), "error", "蓝牙扫描失败（" + code + "），稍后点击重新扫描"));
                });
            }
        };
        ScanCallback current = scanning;
        scanner.startScan(null, new ScanSettings.Builder().setScanMode(ScanSettings.SCAN_MODE_LOW_LATENCY).build(), current);
        main.postDelayed(() -> {
            if (scanning != current) return;
            stopScan();
            List<JSONObject> devices = new ArrayList<>(discovered.values());
            devices.sort((a,b) -> Integer.compare(b.optInt("rssi"), a.optInt("rssi")));
            JSONArray array = new JSONArray(devices);
            events.send(obj("type", "scanResult", "devices", array));
            events.send(obj("type", "scanDone", "devices", array));
        }, 3000);
    }
    private void found(ScanCallback owner, ScanResult result) {
        if (scanning != owner || result.getScanRecord() == null) return;
        ScanRecord record = result.getScanRecord();
        String address = result.getDevice().getAddress();
        String name = record.getDeviceName();
        if (name == null) name = result.getDevice().getName();
        List<ParcelUuid> uuids = record.getServiceUuids();
        boolean recognized = (uuids != null && uuids.contains(new ParcelUuid(SERVICE)))
            || address.equals(knownAddress) || (name != null && name.toLowerCase(Locale.ROOT).contains("duck"));
        // Advertising identity is only a hint; connecting verifies the exact RPC service.
        if (recognized) discovered.put(address, obj("address", address, "name", name == null ? "DUCK" : name, "rssi", result.getRssi()));
    }
    void stopScan() {
        if (scanning != null && scanner != null) {
            try { scanner.stopScan(scanning); } catch (RuntimeException ignored) { }
        }
        scanning = null;
    }
    void cancelScan() {
        boolean active = scanning != null;
        stopScan();
        if (active) events.send(obj("type", "scanDone", "devices", new JSONArray(), "cancelled", true));
    }
    JSONObject connect(String address) throws Exception {
        disconnect();
        if (!BluetoothAdapter.checkBluetoothAddress(address)) throw new IllegalArgumentException("蓝牙地址无效");
        ready = new CompletableFuture<>();
        mtu = 23;
        synchronized (incoming) { incoming.reset(); }
        gatt = adapter().getRemoteDevice(address).connectGatt(context, false, callbacks, BluetoothDevice.TRANSPORT_LE);
        try {
            ready.get(25, TimeUnit.SECONDS);
            JSONObject system = BleHandshake.systemInfo(new BleHandshake.Calls<JSONObject>() {
                @Override public JSONObject info() throws Exception {
                    return rpc("system.info", obj(), 15000);
                }
                @Override public boolean authenticate(String pin) throws Exception {
                    return Boolean.TRUE.equals(rpc("system.authenticate", obj("pin", pin), 15000).opt("authenticated"));
                }
            });
            JSONObject network = rpc("net.status", obj(), 15000);
            return obj("system", system, "net", network, "network", network, "host", network.optString("ip4", ""),
                "name", system.optString("name"), "serial", system.optString("serial"), "address", address);
        } catch (Exception e) { disconnect(); throw e; }
    }
    synchronized JSONObject rpc(String method, JSONObject params, long timeout) throws Exception {
        BluetoothGatt active = gatt;
        BluetoothGattCharacteristic pipe = characteristic;
        if (active == null || pipe == null) throw new IllegalStateException("请先连接鸭子的蓝牙");
        String id = "phone-" + sequence.incrementAndGet();
        byte[] bytes = (obj("jsonrpc", "2.0", "id", id, "method", method, "params", params).toString() + "\n").getBytes(StandardCharsets.UTF_8);
        if (bytes.length > 8192) throw new IllegalArgumentException("蓝牙消息过长");
        CompletableFuture<JSONObject> response = new CompletableFuture<>();
        replies.put(id, response);
        boolean fullyWritten = false;
        try {
            for (int offset = 0; offset < bytes.length; offset += Math.max(20, mtu - 3)) {
                byte[] chunk = Arrays.copyOfRange(bytes, offset, Math.min(bytes.length, offset + Math.max(20, mtu - 3)));
                CompletableFuture<Void> acknowledgement = new CompletableFuture<>();
                write = acknowledgement;
                pipe.setWriteType(BluetoothGattCharacteristic.WRITE_TYPE_DEFAULT);
                pipe.setValue(chunk);
                if (gatt != active || !active.writeCharacteristic(pipe)) throw new IllegalStateException("蓝牙发送失败，请重新连接");
                acknowledgement.get(8, TimeUnit.SECONDS);
            }
            fullyWritten = true;
            JSONObject message = response.get(timeout, TimeUnit.MILLISECONDS);
            if (message.has("error")) {
                JSONObject error = message.getJSONObject("error");
                throw new BleHandshake.RpcException(error.optInt("code", -32603), error.optString("message", "鸭子拒绝了请求"));
            }
            Object result = message.opt("result");
            return result instanceof JSONObject ? (JSONObject)result : obj("value", result);
        } catch (TimeoutException e) {
            dropRpcConnection(); // A partially sent NDJSON request must not contaminate the next request.
            throw new IllegalStateException("蓝牙响应超时，请重新连接", e);
        } catch (Exception e) {
            if (!fullyWritten) dropRpcConnection();
            throw e;
        } finally { replies.remove(id); write = null; }
    }
    private void dropRpcConnection() {
        // Local close clears gatt before the Android disconnect callback can notify the UI.
        disconnect();
        events.send(obj("type", "disconnected", "transport", "ble"));
    }
    void disconnect() {
        BluetoothGatt old = gatt;
        gatt = null;
        characteristic = null;
        fail(new IllegalStateException("蓝牙已断开"));
        if (old != null) { try { old.disconnect(); old.close(); } catch (RuntimeException ignored) { } }
    }
    private void fail(Exception error) {
        if (ready != null) ready.completeExceptionally(error);
        if (write != null) write.completeExceptionally(error);
        for (CompletableFuture<JSONObject> p : replies.values()) p.completeExceptionally(error);
    }
    private void bytes(byte[] value) {
        synchronized (incoming) {
            for (byte b : value) {
                if (b == '\n') {
                    String line = new String(incoming.toByteArray(), StandardCharsets.UTF_8);
                    incoming.reset();
                    try {
                        JSONObject msg = new JSONObject(line);
                        CompletableFuture<JSONObject> p = replies.get(msg.optString("id"));
                        if (p != null) p.complete(msg);
                        else if ("update.progress".equals(msg.optString("method")) && msg.optJSONObject("params") != null)
                            events.send(obj("type", "updateProgress", "progress", msg.getJSONObject("params")));
                    } catch (JSONException e) { fail(new IllegalStateException("蓝牙返回了无效 JSON")); }
                } else {
                    if (incoming.size() >= 65536) { incoming.reset(); fail(new IllegalStateException("蓝牙响应超过大小限制")); return; }
                    incoming.write(b);
                }
            }
        }
    }
    private final BluetoothGattCallback callbacks = new BluetoothGattCallback() {
        @Override public void onConnectionStateChange(BluetoothGatt connection, int status, int state) {
            if (connection != gatt) return;
            if (status != BluetoothGatt.GATT_SUCCESS || state == BluetoothProfile.STATE_DISCONNECTED) {
                fail(new IllegalStateException("蓝牙连接断开（" + status + "）"));
                characteristic = null;
                events.send(obj("type", "disconnected", "transport", "ble"));
            } else if (state == BluetoothProfile.STATE_CONNECTED) {
                if (!connection.requestMtu(185)) connection.discoverServices();
            }
        }
        @Override public void onMtuChanged(BluetoothGatt connection, int size, int status) {
            if (connection != gatt) return;
            if (status == BluetoothGatt.GATT_SUCCESS) mtu = size;
            if (!connection.discoverServices()) fail(new IllegalStateException("无法发现蓝牙服务"));
        }
        @Override public void onServicesDiscovered(BluetoothGatt connection, int status) {
            if (connection != gatt) return;
            BluetoothGattService service = connection.getService(SERVICE);
            characteristic = service == null ? null : service.getCharacteristic(RPC);
            if (status != BluetoothGatt.GATT_SUCCESS || characteristic == null) { fail(new IllegalStateException("此设备没有 DUCK 控制服务")); return; }
            BluetoothGattDescriptor ccc = characteristic.getDescriptor(CCC);
            if (ccc == null || !connection.setCharacteristicNotification(characteristic, true)) { fail(new IllegalStateException("无法订阅蓝牙响应")); return; }
            ccc.setValue(BluetoothGattDescriptor.ENABLE_NOTIFICATION_VALUE);
            if (!connection.writeDescriptor(ccc)) fail(new IllegalStateException("无法启用蓝牙通知"));
        }
        @Override public void onDescriptorWrite(BluetoothGatt connection, BluetoothGattDescriptor descriptor, int status) {
            if (connection != gatt) return;
            if (status != BluetoothGatt.GATT_SUCCESS) { fail(new IllegalStateException("蓝牙订阅失败")); return; }
            // The characteristic read is the API version, not an NDJSON response.
            if (!connection.readCharacteristic(characteristic)) fail(new IllegalStateException("无法读取蓝牙 API 版本"));
        }
        @Override public void onCharacteristicRead(BluetoothGatt connection, BluetoothGattCharacteristic c, int status) {
            if (connection != gatt) return;
            if (status == BluetoothGatt.GATT_SUCCESS) ready.complete(null);
            else fail(new IllegalStateException("读取蓝牙 API 版本失败"));
        }
        @Override public void onCharacteristicWrite(BluetoothGatt connection, BluetoothGattCharacteristic c, int status) {
            if (connection != gatt || write == null) return;
            if (status == BluetoothGatt.GATT_SUCCESS) write.complete(null);
            else write.completeExceptionally(new IllegalStateException("蓝牙写入失败（" + status + "）"));
        }
        @Override public void onCharacteristicChanged(BluetoothGatt connection, BluetoothGattCharacteristic c) {
            if (connection == gatt) bytes(c.getValue());
        }
        @Override public void onCharacteristicChanged(BluetoothGatt connection, BluetoothGattCharacteristic c, byte[] value) {
            if (connection == gatt) bytes(value);
        }
    };
}
