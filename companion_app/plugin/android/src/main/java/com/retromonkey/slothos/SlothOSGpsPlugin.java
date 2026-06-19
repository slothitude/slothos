package com.retromonkey.slothos;

import android.Manifest;
import android.annotation.SuppressLint;
import android.app.Activity;
import android.content.pm.PackageManager;
import android.location.Location;
import android.location.LocationManager;
import android.os.Build;
import android.os.Bundle;
import android.util.Log;

import androidx.core.app.ActivityCompat;

import org.godotengine.godot.Godot;
import org.godotengine.godot.plugin.GodotPlugin;
import org.godotengine.godot.plugin.SignalInfo;
import org.godotengine.godot.plugin.UsedByGodot;

import java.lang.ref.WeakReference;
import java.util.HashSet;
import java.util.Set;

/**
 * Minimal Android LocationManager wrapper for the SlothOS companion.
 *
 * Exposes:
 *   void requestSingleFix(String reqId)   — emit location_updated or permission_denied
 *   boolean hasLocationPermission()
 *   void requestLocationPermission()
 *
 * Signals:
 *   location_updated(String reqId, float lat, float lng, float accuracy_m)
 *   permission_denied(String reqId)
 *
 * Phase A only supports network/GPS single-shot fixes. Continuous tracking
 * arrives in Phase F (wardriving map).
 */
public class SlothOSGpsPlugin extends GodotPlugin {
    private static final String TAG = "SlothOSGps";
    private static final int REQ_LOC = 1002;

    private final WeakReference<Activity> activityRef;
    private LocationManager lm;
    /** Last reqId we asked a fix for, so we can return it to GDScript. */
    private String pendingReqId = "";

    public SlothOSGpsPlugin(Godot godot) {
        super(godot);
        this.activityRef = new WeakReference<>(godot);
        lm = (LocationManager) godot.getSystemService(godot.LOCATION_SERVICE);
    }

    @Override public String getPluginName() { return "SlothOSGps"; }

    @Override
    public Set<SignalInfo> getPluginSignals() {
        Set<SignalInfo> s = new HashSet<>();
        try {
            s.add(new SignalInfo("location_updated",
                String.class, float.class, float.class, float.class));
            s.add(new SignalInfo("permission_denied", String.class));
        } catch (NoSuchMethodException e) {
            Log.e(TAG, "signal def error", e);
        }
        return s;
    }

    @UsedByGodot
    public boolean hasLocationPermission() {
        Activity a = activityRef.get();
        if (a == null) return false;
        return a.checkSelfPermission(Manifest.permission.ACCESS_FINE_LOCATION)
            == PackageManager.PERMISSION_GRANTED;
    }

    @UsedByGodot
    public void requestLocationPermission() {
        Activity a = activityRef.get();
        if (a == null) return;
        ActivityCompat.requestPermissions(a,
            new String[]{Manifest.permission.ACCESS_FINE_LOCATION,
                         Manifest.permission.ACCESS_COARSE_LOCATION},
            REQ_LOC);
    }

    @UsedByGodot
    @SuppressLint("MissingPermission")
    public void requestSingleFix(final String reqId) {
        if (!hasLocationPermission()) {
            emitSignal("permission_denied", reqId);
            return;
        }
        if (lm == null) {
            emitSignal("permission_denied", reqId);
            return;
        }
        pendingReqId = reqId;
        // Try GPS first (more accurate), fall back to network.
        String provider = LocationManager.GPS_PROVIDER;
        if (!lm.isProviderEnabled(provider)) {
            provider = LocationManager.NETWORK_PROVIDER;
        }
        if (!lm.isProviderEnabled(provider)) {
            // Both off — return the last known location if any.
            Location last = lm.getLastKnownLocation(LocationManager.GPS_PROVIDER);
            if (last == null) last = lm.getLastKnownLocation(LocationManager.NETWORK_PROVIDER);
            if (last != null) {
                emitFix(reqId, last);
            } else {
                emitSignal("permission_denied", reqId);
            }
            return;
        }
        lm.requestSingleUpdate(provider, new LocationListenerAdapter() {
            @Override public void onLocationChanged(Location location) {
                emitFix(reqId, location);
                lm.removeUpdates(this);
            }
        }, null);
    }

    private void emitFix(String reqId, Location loc) {
        emitSignal("location_updated", reqId,
            (float) loc.getLatitude(),
            (float) loc.getLongitude(),
            loc.hasAccuracy() ? loc.getAccuracy() : 0.0f);
    }

    /** Trivial LocationListener shim so we only need onLocationChanged. */
    private abstract static class LocationListenerAdapter
        implements android.location.LocationListener {
        @Override public void onProviderDisabled(String provider) {}
        @Override public void onProviderEnabled(String provider) {}
        @Override public void onStatusChanged(String provider, int status, Bundle extras) {}
    }
}
