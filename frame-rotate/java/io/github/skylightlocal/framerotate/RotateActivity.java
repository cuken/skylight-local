package io.github.skylightlocal.framerotate;

import android.app.Activity;
import android.content.Intent;
import android.net.Uri;
import android.os.Bundle;
import android.provider.Settings;
import android.view.Surface;
import android.view.View;
import android.widget.Button;
import android.widget.TextView;
import android.widget.Toast;

/**
 * Turns the frame's display from the frame itself.
 *
 * <p>{@code tools/frame-orientation.sh} already does this over adb, which is no
 * help while standing in front of a wall-mounted panel that is upside down. This
 * is the same two settings writes behind four large buttons.
 *
 * <p>Why two writes and not one: {@code USER_ROTATION} is only consulted while
 * {@code ACCELEROMETER_ROTATION} is off. A frame has no accelerometer to resolve
 * an orientation with, so auto-rotate is switched off as part of every change --
 * leaving it on would make the button appear to do nothing.
 */
public class RotateActivity extends Activity {

    private TextView current;
    private TextView warning;
    private Button grant;

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        setContentView(R.layout.main);

        current = findViewById(R.id.current);
        warning = findViewById(R.id.warning);
        grant = findViewById(R.id.grant);

        grant.setOnClickListener(v -> openWriteSettings());

        bind(R.id.portrait, Surface.ROTATION_90);
        bind(R.id.portrait_flipped, Surface.ROTATION_270);
        bind(R.id.landscape, Surface.ROTATION_0);
        bind(R.id.landscape_flipped, Surface.ROTATION_180);
    }

    @Override
    protected void onResume() {
        super.onResume();
        // Re-checked on every resume rather than once in onCreate, so returning
        // from the permission screen reflects the grant without a restart.
        refresh();
    }

    private void bind(int viewId, int rotation) {
        findViewById(viewId).setOnClickListener(v -> apply(rotation));
    }

    private void apply(int rotation) {
        if (!canWrite()) {
            refresh();
            return;
        }
        try {
            Settings.System.putInt(getContentResolver(),
                    Settings.System.ACCELEROMETER_ROTATION, 0);
            Settings.System.putInt(getContentResolver(),
                    Settings.System.USER_ROTATION, rotation);
        } catch (SecurityException | IllegalArgumentException e) {
            // A revoked permission surfaces here rather than as a silent no-op,
            // which is the failure worth naming: the button appears to work.
            Toast.makeText(this, R.string.write_failed, Toast.LENGTH_LONG).show();
            refresh();
            return;
        }
        refresh();
    }

    /** Reads back the real setting instead of remembering what was asked for. */
    private void refresh() {
        boolean writable = canWrite();
        warning.setVisibility(writable ? View.GONE : View.VISIBLE);
        grant.setVisibility(writable ? View.GONE : View.VISIBLE);
        current.setText(getString(R.string.current_fmt, describe(readRotation())));
    }

    private int readRotation() {
        return Settings.System.getInt(getContentResolver(),
                Settings.System.USER_ROTATION, -1);
    }

    private String describe(int rotation) {
        switch (rotation) {
            case Surface.ROTATION_0:
                return getString(R.string.name_landscape);
            case Surface.ROTATION_90:
                return getString(R.string.name_portrait);
            case Surface.ROTATION_180:
                return getString(R.string.name_landscape_flipped);
            case Surface.ROTATION_270:
                return getString(R.string.name_portrait_flipped);
            default:
                return getString(R.string.name_unknown);
        }
    }

    private boolean canWrite() {
        return Settings.System.canWrite(this);
    }

    /**
     * The adb grant is the normal path; this is what lets the frame recover on
     * its own if the permission is ever lost, without a laptop.
     */
    private void openWriteSettings() {
        Intent intent = new Intent(Settings.ACTION_MANAGE_WRITE_SETTINGS,
                Uri.parse("package:" + getPackageName()));
        intent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        try {
            startActivity(intent);
        } catch (Exception e) {
            Toast.makeText(this, R.string.grant_failed, Toast.LENGTH_LONG).show();
        }
    }
}
