package com.retromonkey.slothos;

import android.Manifest;
import android.annotation.SuppressLint;
import android.app.Activity;
import android.bluetooth.BluetoothAdapter;
import android.bluetooth.BluetoothDevice;
import android.bluetooth.BluetoothManager;
import android.bluetooth.BluetoothSocket;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.os.Build;
import android.util.Log;

import androidx.core.app.ActivityCompat;

import org.godotengine.godot.Godot;
import org.godotengine.godot.plugin.GodotPlugin;
import org.godotengine.godot.plugin.SignalInfo;
import org.godotengine.godot.plugin.UsedByGodot;

import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.lang.ref.WeakReference;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Set;
import java.util.UUID;
import java.util.concurrent.atomic.AtomicBoolean;

/**
 * Godot Android plugin that opens an RFCOMM SPP connection to the SlothOS
 * device (channel 3) and exchanges newline-delimited JSON.
 *
 * Exposes to GDScript (Engine.get_singleton("SlothOSBluetooth")):
 *   void connectTo(String bdaddr)                  — async; emits connection_changed
 *   void sendString(String s)                       — writes one JSON line
 *   void disconnect()
 *   boolean hasBluetoothPermission()
 *   void requestBluetoothPermission()
 *   void openBluetoothSettings()
 *   List&lt;HashMap&lt;String,String&gt;&gt; getBondedDevices()
 *
 * Signals (connected to GDScript via SignalInfo):
 *   connection_changed(boolean connected, String error)
 *   data_received(String line)
 *
 * Threading: socket reads happen on a dedicated reader thread. Writes
 * are synchronised on the output stream. GDScript callbacks are emitted
 * on the Godot main thread via runOnUiThread.
 */
public class SlothOSBluetoothPlugin extends GodotPlugin {
    private static final String TAG = "SlothOSBluetooth";

    /** Standard SPP UUID — must match SPP_UUID on the device. */
    private static final UUID SPP_UUID =
        UUID.fromString("00001101-0000-1000-8000-00805f9b34fb");

    private final WeakReference<Activity> activityRef;
    private BluetoothAdapter adapter;
    private BluetoothSocket socket;
    private OutputStream out;
    private InputStream in;
    private final AtomicBoolean connected = new AtomicBoolean(false);
    private ReaderThread reader;

    public SlothOSBluetoothPlugin(Godot godot) {
        super(godot);
        this.activityRef = new WeakReference<>(godot);
        BluetoothManager bm = (BluetoothManager) godot.getSystemService(
            godot.BLUETOOTH_SERVICE);
        if (bm != null) adapter = bm.getAdapter();
    }

    // ---- Godot plugin boilerplate ----

    @Override
    public String getPluginName() { return "SlothOSBluetooth"; }

    @Override
    public Set<SignalInfo> getPluginSignals() {
        Set<SignalInfo> s = new HashSet<>();
        try {
            s.add(new SignalInfo("connection_changed",
                boolean.class, String.class));
            s.add(new SignalInfo("data_received", String.class));
        } catch (NoSuchMethodException e) {
            Log.e(TAG, "signal def error", e);
        }
        return s;
    }

    // ---- Public API exposed to GDScript ----

    @UsedByGodot
    public boolean hasBluetoothPermission() {
        Activity a = activityRef.get();
        if (a == null) return false;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            return a.checkSelfPermission(Manifest.permission.BLUETOOTH_CONNECT)
                == PackageManager.PERMISSION_GRANTED;
        }
        return true;  // Pre-S: no runtime permission needed.
    }

    @UsedByGodot
    public void requestBluetoothPermission() {
        Activity a = activityRef.get();
        if (a == null) return;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            ActivityCompat.requestPermissions(a,
                new String[]{Manifest.permission.BLUETOOTH_CONNECT}, 1001);
        }
    }

    @UsedByGodot
    public void openBluetoothSettings() {
        Activity a = activityRef.get();
        if (a == null) return;
        Intent intent = new Intent(android.provider.Settings.ACTION_BLUETOOTH_SETTINGS);
        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        a.startActivity(intent);
    }

    @UsedByGodot
    @SuppressLint("MissingPermission")
    public List<HashMap<String, String>> getBondedDevices() {
        List<HashMap<String, String>> out = new ArrayList<>();
        if (adapter == null) return out;
        Set<BluetoothDevice> devs = adapter.getBondedDevices();
        for (BluetoothDevice d : devs) {
            HashMap<String, String> row = new HashMap<>();
            row.put("address", d.getAddress());
            row.put("name", d.getName() != null ? d.getName() : "");
            out.add(row);
        }
        return out;
    }

    @UsedByGodot
    public void connectTo(final String bdaddr) {
        if (adapter == null) {
            emitConnection(false, "no_bluetooth_adapter");
            return;
        }
        if (!hasBluetoothPermission()) {
            emitConnection(false, "no_permission");
            return;
        }
        disconnect();
        new Thread(() -> doConnect(bdaddr), "spp-connect").start();
    }

    @SuppressLint("MissingPermission")
    private void doConnect(String bdaddr) {
        try {
            BluetoothDevice dev = adapter.getRemoteDevice(bdaddr);
            // createRfcommSocketToServiceRecord uses SDP to look up our SPP
            // service on the device; the device advertises channel 3.
            socket = dev.createRfcommSocketToServiceRecord(SPP_UUID);
            socket.connect();
            out = socket.getOutputStream();
            in = socket.getInputStream();
            connected.set(true);
            reader = new ReaderThread();
            reader.start();
            emitConnection(true, "");
        } catch (IOException e) {
            Log.e(TAG, "connect failed: " + e.getMessage());
            emitConnection(false, e.getMessage() != null ? e.getMessage() : "io_error");
            cleanupSocket();
        } catch (SecurityException e) {
            emitConnection(false, "security: " + e.getMessage());
        }
    }

    @UsedByGodot
    public void sendString(final String s) {
        if (!connected.get() || out == null) return;
        new Thread(() -> {
            try {
                out.write(s.getBytes("UTF-8"));
                out.flush();
            } catch (IOException e) {
                Log.w(TAG, "send failed: " + e.getMessage());
                emitConnection(false, "send_failed");
            }
        }, "spp-send").start();
    }

    @UsedByGodot
    public void disconnect() {
        connected.set(false);
        if (reader != null) {
            reader.cancel();
            reader = null;
        }
        cleanupSocket();
    }

    private void cleanupSocket() {
        if (in != null) { try { in.close(); } catch (IOException ignored) {} in = null; }
        if (out != null) { try { out.close(); } catch (IOException ignored) {} out = null; }
        if (socket != null) { try { socket.close(); } catch (IOException ignored) {} socket = null; }
    }

    // ---- Reader thread: buffers bytes, splits on '\n', emits per line ----

    private class ReaderThread extends Thread {
        private final AtomicBoolean run = new AtomicBoolean(true);
        private final byte[] buf = new byte[1024];
        private final StringBuilder pending = new StringBuilder();
        private static final int MAX_PENDING = 64 * 1024;

        @Override
        public void run() {
            while (run.get() && connected.get()) {
                try {
                    int n = in.read(buf);
                    if (n < 0) break;
                    if (n == 0) continue;
                    pending.append(new String(buf, 0, n, "UTF-8"));
                    if (pending.length() > MAX_PENDING) {
                        pending.setLength(0);
                        emitConnection(false, "buffer_overflow");
                        break;
                    }
                    int nl;
                    while ((nl = pending.indexOf("\n")) >= 0) {
                        String line = pending.substring(0, nl);
                        pending.delete(0, nl + 1);
                        emitLine(line);
                    }
                } catch (IOException e) {
                    if (run.get()) {
                        emitConnection(false, "read: " + e.getMessage());
                    }
                    break;
                }
            }
            if (connected.get()) {
                emitConnection(false, "remote_disconnect");
            }
        }

        void cancel() { run.set(false); try { socketCloseUnsafe(); } catch (Exception ignored) {} }
        private void socketCloseUnsafe() throws IOException {
            if (socket != null) socket.close();
        }
    }

    private void emitLine(final String line) {
        // GodotPlugin.emitSignal marshals to the GL thread internally.
        emitSignal("data_received", line);
    }

    private void emitConnection(final boolean ok, final String err) {
        emitSignal("connection_changed", ok, err);
    }
}
