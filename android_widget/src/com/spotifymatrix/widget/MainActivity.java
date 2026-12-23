package com.spotifymatrix.widget;

import android.app.Activity;
import android.appwidget.AppWidgetManager;
import android.content.ComponentName;
import android.content.Intent;
import android.net.Uri;
import android.os.Bundle;
import android.widget.Button;
import android.widget.EditText;
import android.widget.TextView;
import android.widget.Toast;

public class MainActivity extends Activity {
    private TextView statusText;
    private TextView detailText;
    private EditText urlInput;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setContentView(R.layout.activity_main);

        statusText = findViewById(R.id.main_status_text);
        detailText = findViewById(R.id.main_detail_text);
        urlInput = findViewById(R.id.edit_base_url);
        urlInput.setText(MatrixWidgetProvider.getBaseUrl(this));

        Button pinBtn = findViewById(R.id.btn_pin_widget);
        pinBtn.setOnClickListener(v -> requestPinWidget());

        Button refreshBtn = findViewById(R.id.btn_main_refresh);
        refreshBtn.setOnClickListener(v -> loadStatus());

        Button webBtn = findViewById(R.id.btn_main_web);
        webBtn.setOnClickListener(v -> {
            String url = MatrixWidgetProvider.getBaseUrl(this) + "/";
            Intent i = new Intent(Intent.ACTION_VIEW, Uri.parse(url));
            startActivity(i);
        });

        Button saveBtn = findViewById(R.id.btn_save_url);
        saveBtn.setOnClickListener(v -> {
            MatrixWidgetProvider.saveBaseUrl(this, urlInput.getText().toString());
            urlInput.setText(MatrixWidgetProvider.getBaseUrl(this));
            Toast.makeText(this, "Saved & syncing widgets", Toast.LENGTH_SHORT).show();
            loadStatus();
        });

        loadStatus();
    }

    @Override
    protected void onResume() {
        super.onResume();
        loadStatus();
    }

    private void loadStatus() {
        statusText.setText("Connecting...");
        final String baseUrl = MatrixWidgetProvider.getBaseUrl(this);
        new Thread(() -> {
            MatrixWidgetProvider.WidgetSnapshot snap = MatrixWidgetProvider.fetchSnapshot(baseUrl);
            MatrixWidgetProvider.updateAllWidgets(getApplicationContext(), snap);
            runOnUiThread(() -> {
                if (snap.online) {
                    statusText.setText("Connected to matrixspot");
                    detailText.setText(
                            snap.buildSubtitle()
                                    + " \u2022 Mode: " + snap.displayMode
                                    + " \u2022 " + snap.effectiveBrightness + "%"
                                    + (snap.nightDimActive ? " (Night)" : "")
                                    + " \u2022 Accent: " + snap.accentName
                    );
                } else {
                    statusText.setText("Offline \u2014 cannot reach Pi");
                    detailText.setText("Open Tailscale on your phone and turn VPN ON, then tap Refresh.");
                }
            });
        }).start();
    }

    private void requestPinWidget() {
        AppWidgetManager manager = AppWidgetManager.getInstance(this);
        ComponentName provider = new ComponentName(this, MatrixWidgetProvider.class);
        if (manager.isRequestPinAppWidgetSupported()) {
            manager.requestPinAppWidget(provider, null, null);
        } else {
            Toast.makeText(
                    this,
                    "Long-press your home screen -> Widgets -> SpotifyMatrix",
                    Toast.LENGTH_LONG
            ).show();
        }
    }
}
