package com.retromonkey.slothos;

import org.godotengine.godot.Godot;
import org.godotengine.godot.plugin.GodotPlugin;
import org.godotengine.godot.plugin.GodotPluginRegistry;

import java.util.Arrays;
import java.util.List;

/**
 * Registers the SlothOS Godot Android plugins. Godot 4.x discovers this
 * class via the {@code init} entry-point declared in AndroidManifest.xml's
 * meta-data ({@code com.retromonkey.slothos plugin entry path}).
 */
public class SlothOSPluginEntry {
    public static List<GodotPlugin> getPlugins(Godot godot) {
        return Arrays.asList(
            new SlothOSBluetoothPlugin(godot),
            new SlothOSGpsPlugin(godot)
        );
    }

    /** Godot 4.x calls this to retrieve the canonical plugin package name. */
    public static String getPluginPackageName() {
        return "com.retromonkey.slothos";
    }

    /** Optional explicit registration (older Godot 4.x versions). */
    public static void register(Godot godot) {
        GodotPluginRegistry registry = GodotPluginRegistry.getRegistry();
        for (GodotPlugin p : getPlugins(godot)) {
            registry.registerPlugin(p);
        }
    }
}
