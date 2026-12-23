package com.spotifymatrix.widget;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.appwidget.AppWidgetManager;
import android.content.ComponentName;
import android.content.Intent;
import android.content.pm.PackageInfo;
import android.graphics.Color;
import android.net.Uri;
import android.os.Bundle;
import android.provider.Settings;
import android.view.View;
import android.webkit.CookieManager;
import android.webkit.JavascriptInterface;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.TextView;
import android.widget.Toast;

import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.File;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;

public class MainActivity extends Activity {
    private static final int FILE_CHOOSER_REQ = 7001;

    private WebView webView;
    private LinearLayout settingsBar;
    private LinearLayout updateBar;
    private TextView updateText;
    private TextView installUpdateBtn;
    private EditText urlInput;
    private EditText pinInput;
    private ValueCallback<Uri[]> filePathCallback;
    private String pendingApkPath = "/widget.apk";
    private boolean downloadingUpdate = false;

    private class PinBridge {
        @JavascriptInterface
        public void savePin(String pin) {
            if (pin != null) {
                MatrixWidgetProvider.saveWebPin(MainActivity.this, pin.trim());
                MatrixWidgetProvider.refreshAsync(MainActivity.this, null);
                checkForAppUpdate();
            }
        }
    }

    @SuppressLint("SetJavaScriptEnabled")
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setContentView(R.layout.activity_main);

        webView = findViewById(R.id.web_view);
        settingsBar = findViewById(R.id.settings_bar);
        updateBar = findViewById(R.id.update_bar);
        updateText = findViewById(R.id.update_text);
        installUpdateBtn = findViewById(R.id.btn_install_update);
        urlInput = findViewById(R.id.edit_base_url);
        pinInput = findViewById(R.id.edit_web_pin);
        urlInput.setText(MatrixWidgetProvider.getBaseUrl(this));
        pinInput.setText(MatrixWidgetProvider.getWebPin(this));

        installUpdateBtn.setOnClickListener(v -> downloadAndInstallUpdate());

        TextView pinBtn = findViewById(R.id.btn_pin_widget);
        pinBtn.setOnClickListener(v -> requestPinWidget());

        TextView reloadBtn = findViewById(R.id.btn_web_reload);
        reloadBtn.setOnClickListener(v -> {
            syncPinCookieAndLoad();
            checkForAppUpdate();
            MatrixWidgetProvider.refreshAsync(this, null);
        });

        TextView settingsBtn = findViewById(R.id.btn_toggle_settings);
        settingsBtn.setOnClickListener(v -> {
            boolean show = settingsBar.getVisibility() != View.VISIBLE;
            settingsBar.setVisibility(show ? View.VISIBLE : View.GONE);
        });

        Button saveBtn = findViewById(R.id.btn_save_url);
        saveBtn.setOnClickListener(v -> {
            MatrixWidgetProvider.saveBaseUrl(this, urlInput.getText().toString());
            MatrixWidgetProvider.saveWebPin(this, pinInput.getText().toString());
            urlInput.setText(MatrixWidgetProvider.getBaseUrl(this));
            settingsBar.setVisibility(View.GONE);
            Toast.makeText(this, "Saved & loading panel", Toast.LENGTH_SHORT).show();
            syncPinCookieAndLoad();
            checkForAppUpdate();
            MatrixWidgetProvider.refreshAsync(this, null);
        });

        configureWebView();
        syncPinCookieAndLoad();
        checkForAppUpdate();
        MatrixWidgetProvider.refreshAsync(this, null);
    }

    @SuppressLint("SetJavaScriptEnabled")
    private void configureWebView() {
        webView.setBackgroundColor(Color.parseColor("#09090B"));
        CookieManager.getInstance().setAcceptCookie(true);
        WebSettings ws = webView.getSettings();
        ws.setJavaScriptEnabled(true);
        ws.setDomStorageEnabled(true);
        ws.setDatabaseEnabled(true);
        ws.setLoadWithOverviewMode(true);
        ws.setUseWideViewPort(true);
        ws.setCacheMode(WebSettings.LOAD_DEFAULT);

        webView.addJavascriptInterface(new PinBridge(), "MatrixAndroid");

        webView.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                Uri uri = request.getUrl();
                String base = MatrixWidgetProvider.getBaseUrl(MainActivity.this);
                String full = uri.toString();
                if (full.startsWith(base)) {
                    if (full.endsWith(".apk")) {
                        startActivity(new Intent(Intent.ACTION_VIEW, uri));
                        return true;
                    }
                    return false;
                }
                startActivity(new Intent(Intent.ACTION_VIEW, uri));
                return true;
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest request, WebResourceError error) {
                if (request.isForMainFrame()) {
                    showOfflinePage();
                }
            }
        });

        webView.setWebChromeClient(new WebChromeClient() {
            @Override
            public boolean onShowFileChooser(
                    WebView view,
                    ValueCallback<Uri[]> callback,
                    FileChooserParams params) {
                if (filePathCallback != null) {
                    filePathCallback.onReceiveValue(null);
                    filePathCallback = null;
                }
                filePathCallback = callback;
                try {
                    Intent intent = params.createIntent();
                    startActivityForResult(intent, FILE_CHOOSER_REQ);
                    return true;
                } catch (Exception e) {
                    filePathCallback = null;
                    Toast.makeText(MainActivity.this, "No file picker available", Toast.LENGTH_SHORT).show();
                    return false;
                }
            }
        });
    }

    private void syncPinCookieAndLoad() {
        final String base = MatrixWidgetProvider.getBaseUrl(this);
        final String pin = MatrixWidgetProvider.getWebPin(this);
        if (pin == null || pin.isEmpty()) {
            webView.loadUrl(base + "/");
            return;
        }
        new Thread(() -> {
            HttpURLConnection conn = null;
            try {
                URL url = new URL(base + "/api/login");
                conn = (HttpURLConnection) url.openConnection();
                conn.setRequestMethod("POST");
                conn.setConnectTimeout(4500);
                conn.setReadTimeout(4500);
                conn.setDoOutput(true);
                conn.setRequestProperty("Content-Type", "application/json");
                byte[] body = new JSONObject().put("pin", pin).toString().getBytes(StandardCharsets.UTF_8);
                try (OutputStream os = conn.getOutputStream()) {
                    os.write(body);
                }
                if (conn.getResponseCode() == 200) {
                    String setCookie = conn.getHeaderField("Set-Cookie");
                    if (setCookie != null && !setCookie.isEmpty()) {
                        CookieManager cm = CookieManager.getInstance();
                        cm.setCookie(base, setCookie);
                        cm.flush();
                    }
                }
            } catch (Exception ignored) {
            } finally {
                if (conn != null) {
                    conn.disconnect();
                }
            }
            runOnUiThread(() -> webView.loadUrl(base + "/"));
        }).start();
    }

    private void showOfflinePage() {
        String base = MatrixWidgetProvider.getBaseUrl(this);
        String html = "<!DOCTYPE html><html><head><meta name='viewport' content='width=device-width,initial-scale=1'>"
                + "<style>body{background:#09090b;color:#f4f4f5;font-family:sans-serif;padding:28px;text-align:center}"
                + ".card{background:#15151b;border:1px solid #2e2e38;border-radius:18px;padding:24px;margin-top:24px}"
                + "h2{margin:0 0 8px;font-size:19px}p{color:#a1a1aa;font-size:13px;line-height:1.5}"
                + "a{display:inline-block;margin-top:16px;padding:11px 22px;border-radius:12px;background:#00dcdc33;"
                + "border:1px solid #00dcdc;color:#67e8f9;text-decoration:none;font-weight:700;font-size:13px}</style></head>"
                + "<body><div class='card'><h2>Can't reach matrixspot</h2>"
                + "<p>Check your internet connection (or server URL in &#9881;), then tap Retry.</p>"
                + "<p style='font-size:11px;color:#71717a'>" + base + "</p>"
                + "<a href='" + base + "/'>Retry</a></div></body></html>";
        webView.loadDataWithBaseURL(null, html, "text/html", "utf-8", null);
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        if (requestCode == FILE_CHOOSER_REQ) {
            if (filePathCallback != null) {
                Uri[] results = WebChromeClient.FileChooserParams.parseResult(resultCode, data);
                filePathCallback.onReceiveValue(results);
                filePathCallback = null;
            }
            return;
        }
        super.onActivityResult(requestCode, resultCode, data);
    }

    @Override
    public void onBackPressed() {
        if (webView != null && webView.canGoBack()) {
            webView.goBack();
            return;
        }
        super.onBackPressed();
    }

    @Override
    protected void onPause() {
        super.onPause();
        MatrixWidgetProvider.refreshAsync(this, null);
    }

    private void checkForAppUpdate() {
        final String base = MatrixWidgetProvider.getBaseUrl(this);
        final String pin = MatrixWidgetProvider.getWebPin(this);
        new Thread(() -> {
            HttpURLConnection conn = null;
            try {
                PackageInfo pkg = getPackageManager().getPackageInfo(getPackageName(), 0);
                int localCode = pkg.versionCode;

                URL url = new URL(base + "/api/widget-version");
                conn = (HttpURLConnection) url.openConnection();
                conn.setRequestMethod("GET");
                conn.setConnectTimeout(4500);
                conn.setReadTimeout(4500);
                if (pin != null && !pin.isEmpty()) {
                    conn.setRequestProperty("X-Matrix-Pin", pin);
                }
                if (conn.getResponseCode() != 200) {
                    return;
                }
                StringBuilder sb = new StringBuilder();
                try (BufferedReader br = new BufferedReader(
                        new InputStreamReader(conn.getInputStream(), StandardCharsets.UTF_8))) {
                    String line;
                    while ((line = br.readLine()) != null) {
                        sb.append(line);
                    }
                }
                JSONObject obj = new JSONObject(sb.toString());
                if (!obj.optBoolean("available", false)) {
                    return;
                }
                int remoteCode = obj.optInt("versionCode", 0);
                String remoteName = obj.optString("versionName", String.valueOf(remoteCode));
                String apkUrl = obj.optString("apkUrl", "/widget.apk");
                if (remoteCode > localCode) {
                    pendingApkPath = apkUrl.startsWith("/") ? apkUrl : "/" + apkUrl;
                    runOnUiThread(() -> {
                        updateText.setText("Update v" + remoteName + " ready");
                        installUpdateBtn.setText("Update Now");
                        updateBar.setVisibility(View.VISIBLE);
                    });
                } else {
                    runOnUiThread(() -> updateBar.setVisibility(View.GONE));
                }
            } catch (Exception ignored) {
            } finally {
                if (conn != null) {
                    conn.disconnect();
                }
            }
        }).start();
    }

    private void downloadAndInstallUpdate() {
        if (downloadingUpdate) {
            return;
        }
        if (!getPackageManager().canRequestPackageInstalls()) {
            Intent perm = new Intent(
                    Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                    Uri.parse("package:" + getPackageName())
            );
            startActivity(perm);
            Toast.makeText(
                    this,
                    "Allow installs from SpotifyMatrix, then tap Update Now again",
                    Toast.LENGTH_LONG
            ).show();
            return;
        }
        downloadingUpdate = true;
        installUpdateBtn.setText("Downloading...");
        final String base = MatrixWidgetProvider.getBaseUrl(this);
        final String pin = MatrixWidgetProvider.getWebPin(this);
        final String apkPath = pendingApkPath;

        new Thread(() -> {
            HttpURLConnection conn = null;
            try {
                File outFile = new File(getCacheDir(), ApkFileProvider.APK_FILENAME);
                URL url = new URL(base + apkPath);
                conn = (HttpURLConnection) url.openConnection();
                conn.setRequestMethod("GET");
                conn.setConnectTimeout(10000);
                conn.setReadTimeout(25000);
                if (pin != null && !pin.isEmpty()) {
                    conn.setRequestProperty("X-Matrix-Pin", pin);
                }
                if (conn.getResponseCode() != 200) {
                    throw new RuntimeException("HTTP " + conn.getResponseCode());
                }
                try (InputStream is = conn.getInputStream();
                     FileOutputStream fos = new FileOutputStream(outFile)) {
                    byte[] buf = new byte[8192];
                    int n;
                    while ((n = is.read(buf)) > 0) {
                        fos.write(buf, 0, n);
                    }
                }
                Uri contentUri = Uri.parse("content://" + ApkFileProvider.AUTHORITY + "/" + ApkFileProvider.APK_FILENAME);
                Intent install = new Intent(Intent.ACTION_VIEW);
                install.setDataAndType(contentUri, "application/vnd.android.package-archive");
                install.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION | Intent.FLAG_ACTIVITY_NEW_TASK);
                runOnUiThread(() -> {
                    downloadingUpdate = false;
                    installUpdateBtn.setText("Install");
                    startActivity(install);
                });
            } catch (Exception e) {
                runOnUiThread(() -> {
                    downloadingUpdate = false;
                    installUpdateBtn.setText("Retry");
                    Toast.makeText(MainActivity.this, "Update download failed: " + e.getMessage(), Toast.LENGTH_LONG).show();
                });
            } finally {
                if (conn != null) {
                    conn.disconnect();
                }
            }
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
