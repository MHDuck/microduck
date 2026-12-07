package cn.microduck.controller;

import java.io.IOException;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;

public final class NetworkBindingTest {
    static void check(boolean value, String message) { if (!value) throw new AssertionError(message); }
    static NetworkBinding.Candidate<String> network(String name, boolean wifi, boolean vpn, boolean ethernet, boolean connected, String ip4) {
        return new NetworkBinding.Candidate<>(name, wifi, vpn, ethernet, connected, wifi ? "local-wifi" : "", ip4, 24);
    }
    static void reject(List<NetworkBinding.Candidate<String>> candidates, String active, boolean emulator) throws Exception {
        try { NetworkBinding.select(candidates, active, "192.168.3.130", emulator); throw new AssertionError("must not choose a cellular network"); }
        catch (IOException error) { check(error.getMessage().contains("192.168.3.130"), "error must identify the actual target"); }
    }
    static final class FakeBinder implements NetworkBinding.Binder<String> {
        String current, refused;
        final List<String> calls = new ArrayList<>();
        FakeBinder(String current) { this.current = current; }
        public String bound() { return current; }
        public boolean bind(String network) {
            calls.add(network);
            if (network != null && network.equals(refused)) return false;
            current = network; return true;
        }
    }
    public static void main(String[] args) throws Exception {
        NetworkBinding.Candidate<String> cell = network("cell", false, false, false, true, "10.1.0.1");
        NetworkBinding.Candidate<String> wifi = network("wifi", true, false, false, true, "192.168.3.22");
        check(NetworkBinding.select(Arrays.asList(cell, wifi), "cell", "192.168.3.130", false) == wifi,
            "a connected Wi-Fi without internet validation must beat the cellular default");
        NetworkBinding.Candidate<String> vpn = network("vpn", true, true, false, true, "10.8.0.2");
        check(NetworkBinding.select(Arrays.asList(wifi, vpn), "vpn", "192.168.3.130", false) == vpn,
            "active VPN must win even when it also reports Wi-Fi transport");
        check(vpn.transport().equals("vpn"), "VPN diagnostic must not be mislabeled as Wi-Fi");
        check(NetworkBinding.select(Arrays.asList(wifi, vpn), "wifi", "192.168.3.130", false) == wifi,
            "an unrelated inactive VPN must not forbid Wi-Fi");
        NetworkBinding.Candidate<String> wrongWifi = network("other-wifi", true, false, false, true, "192.168.8.22");
        check(NetworkBinding.select(Arrays.asList(wrongWifi, wifi), "other-wifi", "192.168.3.130", false) == wifi,
            "prefer the Wi-Fi subnet that contains the duck");
        NetworkBinding.Candidate<String> connecting = network("connecting-wifi", true, false, false, false, "192.168.3.22");
        reject(Arrays.asList(cell, connecting), "cell", false);
        reject(Arrays.asList(cell), "cell", true);
        NetworkBinding.Candidate<String> ethernet = network("ethernet", false, false, true, true, "10.0.2.15");
        check(NetworkBinding.select(Arrays.asList(ethernet), "ethernet", "10.0.2.2", true) == ethernet, "emulator ethernet is explicit");
        reject(Arrays.asList(ethernet), "ethernet", false);

        FakeBinder stableBinder = new FakeBinder("cellular-default");
        NetworkBinding<String> stable = new NetworkBinding<>(stableBinder);
        check(stable.replace(10, "wifi") && stable.replace(11, "wifi"), "same Wi-Fi session can transfer ownership");
        check(stableBinder.calls.equals(Arrays.asList("wifi")), "same Wi-Fi reconnect must not unbind to cellular then rebind");
        check(!stable.release(10) && stableBinder.current.equals("wifi"), "old reconnect cleanup cannot release transferred binding");
        check(stable.release(11) && stableBinder.current.equals("cellular-default"), "final owner still restores original network");
        check(stableBinder.calls.equals(Arrays.asList("wifi", "cellular-default")), "original network restored exactly once");
        stable.replace(12, "wifi"); stableBinder.current = "external-network";
        check(stable.replace(13, "wifi"), "reconnect can reacquire after another owner changes routing");
        check(stable.release(13) && stableBinder.current.equals("external-network"), "reacquiring preserves new external owner");

        FakeBinder binder = new FakeBinder("original");
        NetworkBinding<String> binding = new NetworkBinding<>(binder);
        check(binding.replace(1, "wifi-1") && binder.current.equals("wifi-1"), "bind the chosen network");
        check(binding.replace(2, "wifi-2") && binder.current.equals("wifi-2"), "replace a session binding");
        check(!binding.release(1) && binder.current.equals("wifi-2"), "old failure/loss/finally cannot unbind the new generation");
        check(binding.release(2) && binder.current.equals("original"), "restore the original process binding");
        check(!binding.release(2), "release is idempotent");
        check(binding.replace(3, null) && binder.current == null, "VPN/loopback follows the system default without a physical Wi-Fi bind");
        binding.release(3); check(binder.current.equals("original"), "restore pre-existing binding after the default route lease");
        binder.refused = "unavailable";
        check(!binding.replace(4, "unavailable") && binder.current.equals("original"), "failed bind must preserve the original route");
        check(!binding.release(4), "a failed bind cannot own a generation");
        binder.refused = null; binding.replace(5, "wifi"); binder.refused = "original";
        binding.release(5); check(binder.current == null, "an unavailable previous network must fall back to system routing");
        binder.refused = null; binding.replace(6, "wifi"); binder.current = "new-external-owner";
        binding.release(6); check(binder.current.equals("new-external-owner"), "do not overwrite someone else's newer process binding");
        System.out.println("Network routing and generation ownership branches passed; fake networks only");
    }
}
