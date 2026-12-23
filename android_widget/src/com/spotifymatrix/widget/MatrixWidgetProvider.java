package com.spotifymatrix.widget;

import android.app.PendingIntent;
import android.appwidget.AppWidgetManager;
import android.appwidget.AppWidgetProvider;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.BitmapShader;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.LinearGradient;
import android.graphics.Paint;
import android.graphics.PorterDuff;
import android.graphics.PorterDuffXfermode;
import android.graphics.RadialGradient;
import android.graphics.Rect;
import android.graphics.RectF;
import android.graphics.Shader;
import android.os.Bundle;
import android.widget.RemoteViews;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

public class MatrixWidgetProvider extends AppWidgetProvider {
    public static final String ACTION_TAP = "com.spotifymatrix.widget.ACTION_TAP";
    public static final String EXTRA_PATH = "path";

    public static final String PREFS_NAME = "spotifymatrix_widget";
    public static final String KEY_BASE_URL = "base_url";
    public static final String KEY_WEB_PIN = "web_pin";
    public static final String DEFAULT_BASE_URL = "https://matrixspot.tailec6ee7.ts.net";

    private static final int TALL_THRESHOLD_DP = 195;

    private static final int DEFAULT_CONTRAST_RGB = Color.rgb(0, 220, 220);
    private static final int DEFAULT_ALBUM_RGB = Color.rgb(30, 215, 96);
    private static final int PURPLE_RGB = Color.rgb(180, 60, 255);
    private static final int GREEN_RGB = Color.rgb(30, 215, 96);
    private static final int NIGHT_INDIGO_RGB = Color.rgb(129, 140, 248);
    private static final int SLEEP_RED_RGB = Color.rgb(248, 113, 113);
    private static final int WEATHER_SKY_RGB = Color.rgb(56, 189, 248);

    private static final ExecutorService EXECUTOR = Executors.newSingleThreadExecutor();

    private static String cachedArtUrl = null;
    private static Bitmap cachedArtBitmap = null;

    public static String getBaseUrl(Context context) {
        SharedPreferences prefs = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE);
        String url = prefs.getString(KEY_BASE_URL, DEFAULT_BASE_URL);
        if (url == null || url.trim().isEmpty()) {
            return DEFAULT_BASE_URL;
        }
        url = url.trim();
        while (url.endsWith("/")) {
            url = url.substring(0, url.length() - 1);
        }
        return url;
    }

    public static void saveBaseUrl(Context context, String rawUrl) {
        String clean = rawUrl == null ? "" : rawUrl.trim();
        if (clean.isEmpty()) {
            clean = DEFAULT_BASE_URL;
        }
        if (!clean.startsWith("http://") && !clean.startsWith("https://")) {
            clean = "https://" + clean;
        }
        while (clean.endsWith("/")) {
            clean = clean.substring(0, clean.length() - 1);
        }
        context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
                .edit()
                .putString(KEY_BASE_URL, clean)
                .apply();
    }

    public static String getWebPin(Context context) {
        String pin = context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
                .getString(KEY_WEB_PIN, "");
        return pin == null ? "" : pin.trim();
    }

    public static void saveWebPin(Context context, String rawPin) {
        String clean = rawPin == null ? "" : rawPin.trim();
        context.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)
                .edit()
                .putString(KEY_WEB_PIN, clean)
                .apply();
    }

    @Override
    public void onUpdate(Context context, AppWidgetManager appWidgetManager, int[] appWidgetIds) {
        PendingResult result = goAsync();
        final Context appCtx = context.getApplicationContext();
        EXECUTOR.execute(() -> {
            try {
                WidgetSnapshot snap = fetchSnapshot(appCtx);
                updateAllWidgets(appCtx, snap);
            } finally {
                result.finish();
            }
        });
    }

    @Override
    public void onAppWidgetOptionsChanged(
            Context context, AppWidgetManager appWidgetManager, int appWidgetId, Bundle newOptions) {
        super.onAppWidgetOptionsChanged(context, appWidgetManager, appWidgetId, newOptions);
        final Context appCtx = context.getApplicationContext();
        final PendingResult result = goAsync();
        EXECUTOR.execute(() -> {
            try {
                WidgetSnapshot snap = fetchSnapshot(appCtx);
                updateAllWidgets(appCtx, snap);
            } finally {
                result.finish();
            }
        });
    }

    @Override
    public void onReceive(Context context, Intent intent) {
        super.onReceive(context, intent);
        if (intent == null || !ACTION_TAP.equals(intent.getAction())) {
            return;
        }
        final String path = intent.getStringExtra(EXTRA_PATH);
        final Context appCtx = context.getApplicationContext();
        final PendingResult result = goAsync();
        EXECUTOR.execute(() -> {
            try {
                String baseUrl = getBaseUrl(appCtx);
                String pin = getWebPin(appCtx);
                if (path != null && !path.isEmpty() && !"/refresh".equals(path)) {
                    httpGet(baseUrl + path, pin, 4500);
                }
                WidgetSnapshot snap = fetchSnapshot(appCtx);
                updateAllWidgets(appCtx, snap);
            } finally {
                result.finish();
            }
        });
    }

    public static void refreshAsync(Context context, Runnable onDone) {
        final Context appCtx = context.getApplicationContext();
        EXECUTOR.execute(() -> {
            WidgetSnapshot snap = fetchSnapshot(appCtx);
            updateAllWidgets(appCtx, snap);
            if (onDone != null) {
                onDone.run();
            }
        });
    }

    public static void updateAllWidgets(Context context, WidgetSnapshot snap) {
        AppWidgetManager manager = AppWidgetManager.getInstance(context);
        ComponentName provider = new ComponentName(context, MatrixWidgetProvider.class);
        int[] ids = manager.getAppWidgetIds(provider);
        if (ids == null || ids.length == 0) {
            return;
        }
        Bitmap art = (snap.online && snap.isPlaying) ? fetchAlbumArtCached(snap.imageUrl) : null;
        for (int id : ids) {
            Bundle opts = manager.getAppWidgetOptions(id);
            int minH = opts != null ? opts.getInt(AppWidgetManager.OPTION_APPWIDGET_MIN_HEIGHT, 140) : 140;
            boolean isTall = minH >= TALL_THRESHOLD_DP;
            RemoteViews views = buildRemoteViews(context, snap, art, isTall);
            manager.updateAppWidget(id, views);
        }
    }

    private static RemoteViews buildRemoteViews(Context context, WidgetSnapshot snap, Bitmap art, boolean isTall) {
        RemoteViews views = new RemoteViews(
                context.getPackageName(),
                isTall ? R.layout.widget_matrix_tall : R.layout.widget_matrix
        );

        int contrastCol = snap.online ? snap.contrastRgb : DEFAULT_CONTRAST_RGB;
        int albumCol = snap.online ? snap.albumRgb : DEFAULT_ALBUM_RGB;
        int accentCol = snap.online ? snap.accentRgb : DEFAULT_CONTRAST_RGB;
        int contrastText = liftReadable(contrastCol);
        int albumText = liftReadable(albumCol);
        int accentText = liftReadable(accentCol);

        // Layer 0: Smooth Gaussian-like blurred album cover + dual Album/Active-Accent glow & gradient border
        int cardW = 360;
        int cardH = isTall ? 280 : 210;
        views.setImageViewBitmap(
                R.id.bg_card,
                renderCardBackground(cardW, cardH, art, albumCol, accentCol, snap.online, snap.sleeping)
        );

        // Hero thumbnail: sharp rounded album cover or glowing matrix vinyl emblem
        views.setImageViewBitmap(
                R.id.album_art,
                renderHeroThumbnail(art, albumCol, accentCol, snap.isPlaying && art != null, snap.sleeping)
        );

        // Text hierarchy
        views.setTextViewText(R.id.title_text, snap.buildTitle());
        views.setTextViewText(R.id.subtitle_text, snap.buildSubtitle());
        views.setImageViewResource(R.id.status_dot, snap.online ? R.drawable.dot_online : R.drawable.dot_offline);
        views.setTextViewText(R.id.meta_text, snap.buildMeta());
        int metaColor = snap.pinRequired
                ? Color.parseColor("#FBBF24")
                : (snap.sleeping ? Color.parseColor("#FCA5A5") : accentText);
        views.setTextColor(R.id.meta_text, metaColor);

        // Night Dim toggle pill — crystal-clear 3 states: Off / Auto (armed) / Dim (active now)
        boolean nightOn = snap.online && snap.nightDimEnabled;
        if (nightOn && snap.nightDimActive) {
            views.setImageViewBitmap(R.id.bg_btn_night, renderPillBitmap(104, 36, NIGHT_INDIGO_RGB, true, null));
            views.setTextViewText(R.id.txt_btn_night, "\u263E Dim");
            views.setTextColor(R.id.txt_btn_night, Color.parseColor("#FFFFFF"));
        } else if (nightOn) {
            views.setImageViewBitmap(R.id.bg_btn_night, renderPillBitmap(104, 36, NIGHT_INDIGO_RGB, true, null));
            views.setTextViewText(R.id.txt_btn_night, "\u263E Auto");
            views.setTextColor(R.id.txt_btn_night, Color.parseColor("#E0E7FF"));
        } else {
            views.setImageViewResource(R.id.bg_btn_night, R.drawable.pill_idle);
            views.setTextViewText(R.id.txt_btn_night, "\u263E Off");
            views.setTextColor(R.id.txt_btn_night, Color.parseColor("#A1A1AA"));
        }

        // Sleep / Power pill
        if (snap.online && snap.sleeping) {
            views.setImageViewBitmap(R.id.bg_btn_sleep, renderPillBitmap(112, 32, SLEEP_RED_RGB, true, null));
            views.setTextViewText(R.id.txt_btn_sleep, "Wake");
            views.setTextColor(R.id.txt_btn_sleep, Color.parseColor("#FEE2E2"));
        } else {
            views.setImageViewResource(R.id.bg_btn_sleep, R.drawable.pill_idle);
            views.setTextViewText(R.id.txt_btn_sleep, isTall ? "Power Off" : "Off");
            views.setTextColor(R.id.txt_btn_sleep, Color.parseColor("#D4D4D8"));
        }

        // Mode & Brightness docks follow the LIVE active accent color (Contrast / Album / Purple / Green)
        Bitmap activeDockPill = renderPillBitmap(104, 38, accentCol, true, null);
        setDockPill(views, R.id.bg_mode_default, R.id.txt_mode_default,
                snap.online && "default".equals(snap.displayMode), activeDockPill, accentText);
        setDockPill(views, R.id.bg_mode_lyrics, R.id.txt_mode_lyrics,
                snap.online && "lyrics".equals(snap.displayMode), activeDockPill, accentText);
        setDockPill(views, R.id.bg_mode_cd, R.id.txt_mode_cd,
                snap.online && "cd".equals(snap.displayMode), activeDockPill, accentText);
        setDockPill(views, R.id.bg_mode_clock, R.id.txt_mode_clock,
                snap.online && "clock".equals(snap.displayMode), activeDockPill, accentText);

        setDockPill(views, R.id.bg_b_20, R.id.txt_b_20,
                snap.online && !snap.sleeping && snap.brightness == 20, activeDockPill, accentText);
        setDockPill(views, R.id.bg_b_40, R.id.txt_b_40,
                snap.online && !snap.sleeping && snap.brightness == 40, activeDockPill, accentText);
        setDockPill(views, R.id.bg_b_65, R.id.txt_b_65,
                snap.online && !snap.sleeping && snap.brightness == 65, activeDockPill, accentText);
        setDockPill(views, R.id.bg_b_90, R.id.txt_b_90,
                snap.online && !snap.sleeping && snap.brightness == 90, activeDockPill, accentText);

        // Accent swatch chips with LIVE color indicator dots
        setSwatchPill(views, R.id.bg_a_contrast, R.id.txt_a_contrast,
                contrastCol, snap.online && "contrast".equals(snap.accentName), contrastText, "#E4E4E7");
        setSwatchPill(views, R.id.bg_a_auto, R.id.txt_a_auto,
                albumCol, snap.online && "auto".equals(snap.accentName), albumText, "#E4E4E7");
        setSwatchPill(views, R.id.bg_a_neon, R.id.txt_a_neon,
                PURPLE_RGB, snap.online && "neon".equals(snap.accentName), Color.parseColor("#F3E8FF"), "#D8B4FE");
        setSwatchPill(views, R.id.bg_a_spotify, R.id.txt_a_spotify,
                GREEN_RGB, snap.online && "spotify".equals(snap.accentName), Color.parseColor("#DCFCE7"), "#86EFAC");

        // Header / backdrop opens MainActivity (embedded full webpage!)
        Intent appIntent = new Intent(context, MainActivity.class);
        appIntent.setFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        PendingIntent appPi = PendingIntent.getActivity(
                context, 100, appIntent, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        views.setOnClickPendingIntent(R.id.widget_root, appPi);
        views.setOnClickPendingIntent(R.id.album_art, appPi);
        views.setOnClickPendingIntent(R.id.hero_text, appPi);

        // Common action bindings
        bindTap(context, views, R.id.btn_night, 101, "/night-dim?set=toggle");
        bindTap(context, views, R.id.btn_sleep, 102, "/sleep?set=toggle");
        bindTap(context, views, R.id.btn_refresh, 103, "/refresh");

        bindTap(context, views, R.id.btn_mode_default, 201, "/mode?set=default");
        bindTap(context, views, R.id.btn_mode_lyrics, 202, "/mode?set=lyrics");
        bindTap(context, views, R.id.btn_mode_cd, 203, "/mode?set=cd");
        bindTap(context, views, R.id.btn_mode_clock, 204, "/mode?set=clock");

        bindTap(context, views, R.id.btn_b_20, 301, "/brightness?set=20");
        bindTap(context, views, R.id.btn_b_40, 302, "/brightness?set=40");
        bindTap(context, views, R.id.btn_b_65, 303, "/brightness?set=65");
        bindTap(context, views, R.id.btn_b_90, 304, "/brightness?set=90");

        bindTap(context, views, R.id.btn_a_contrast, 401, "/accent?set=contrast");
        bindTap(context, views, R.id.btn_a_auto, 402, "/accent?set=auto");
        bindTap(context, views, R.id.btn_a_neon, 403, "/accent?set=neon");
        bindTap(context, views, R.id.btn_a_spotify, 404, "/accent?set=spotify");

        // Tall 4th row: Lyrics Style + Clock Weather toggle
        if (isTall) {
            setDockPill(views, R.id.bg_ly_karaoke, R.id.txt_ly_karaoke,
                    snap.online && "karaoke".equals(snap.lyricsStyle), activeDockPill, accentText);
            setDockPill(views, R.id.bg_ly_scroll, R.id.txt_ly_scroll,
                    snap.online && "scroll".equals(snap.lyricsStyle), activeDockPill, accentText);
            setDockPill(views, R.id.bg_ly_pop, R.id.txt_ly_pop,
                    snap.online && "pop".equals(snap.lyricsStyle), activeDockPill, accentText);

            if (snap.online && snap.clockWeatherEnabled) {
                views.setImageViewBitmap(R.id.bg_wx_toggle, renderPillBitmap(104, 38, WEATHER_SKY_RGB, true, null));
                views.setTextColor(R.id.txt_wx_toggle, Color.parseColor("#E0F2FE"));
            } else {
                views.setImageViewBitmap(R.id.bg_wx_toggle, null);
                views.setTextColor(R.id.txt_wx_toggle, Color.parseColor("#D4D4D8"));
            }

            bindTap(context, views, R.id.btn_ly_karaoke, 501, "/lyrics-style?set=karaoke");
            bindTap(context, views, R.id.btn_ly_scroll, 502, "/lyrics-style?set=scroll");
            bindTap(context, views, R.id.btn_ly_pop, 503, "/lyrics-style?set=pop");
            bindTap(context, views, R.id.btn_wx_toggle, 504, "/clock-weather-toggle?set=toggle");
        }

        return views;
    }

    private static void setDockPill(
            RemoteViews views, int bgId, int txtId, boolean active, Bitmap activeBmp, int activeTextColor) {
        if (active) {
            views.setImageViewBitmap(bgId, activeBmp);
            views.setTextColor(txtId, activeTextColor);
        } else {
            views.setImageViewBitmap(bgId, null);
            views.setTextColor(txtId, Color.parseColor("#D4D4D8"));
        }
    }

    private static void setSwatchPill(
            RemoteViews views, int bgId, int txtId, int swatchColor,
            boolean active, int activeTextColor, String idleTextHex) {
        views.setImageViewBitmap(bgId, renderPillBitmap(104, 38, swatchColor, active, swatchColor));
        views.setTextColor(txtId, active ? activeTextColor : Color.parseColor(idleTextHex));
    }

    private static void bindTap(Context context, RemoteViews views, int viewId, int reqCode, String path) {
        Intent intent = new Intent(context, MatrixWidgetProvider.class);
        intent.setAction(ACTION_TAP);
        intent.putExtra(EXTRA_PATH, path);
        PendingIntent pi = PendingIntent.getBroadcast(
                context, reqCode, intent, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        views.setOnClickPendingIntent(viewId, pi);
    }

    // ── True Smooth Gaussian-Like Blur (zero pixelation!) ──

    private static Bitmap centerCropBitmap(Bitmap src, int targetW, int targetH) {
        int sw = src.getWidth();
        int sh = src.getHeight();
        float srcRatio = (float) sw / sh;
        float dstRatio = (float) targetW / targetH;
        int cw = sw;
        int ch = sh;
        int x = 0;
        int y = 0;
        if (srcRatio > dstRatio) {
            cw = Math.max(1, Math.round(sh * dstRatio));
            x = (sw - cw) / 2;
        } else {
            ch = Math.max(1, Math.round(sw / dstRatio));
            y = (sh - ch) / 2;
        }
        Bitmap cropped = Bitmap.createBitmap(src, x, y, cw, ch);
        Bitmap scaled = Bitmap.createScaledBitmap(cropped, targetW, targetH, true);
        if (cropped != src && cropped != scaled) {
            cropped.recycle();
        }
        return scaled;
    }

    private static Bitmap smoothBlur(Bitmap src, int targetW, int targetH, int radius) {
        Bitmap work = centerCropBitmap(src, targetW, targetH);
        int w = work.getWidth();
        int h = work.getHeight();
        int[] pix = new int[w * h];
        int[] tmp = new int[w * h];
        work.getPixels(pix, 0, w, 0, 0, w, h);

        // 3-pass separable box blur approximates a silky Gaussian blur in ~3ms with zero blocks.
        for (int pass = 0; pass < 3; pass++) {
            boxBlurHorizontal(pix, tmp, w, h, radius);
            boxBlurVertical(tmp, pix, w, h, radius);
        }

        Bitmap out = Bitmap.createBitmap(w, h, Bitmap.Config.ARGB_8888);
        out.setPixels(pix, 0, w, 0, 0, w, h);
        work.recycle();
        return out;
    }

    private static void boxBlurHorizontal(int[] src, int[] dst, int w, int h, int radius) {
        int span = radius * 2 + 1;
        for (int y = 0; y < h; y++) {
            int row = y * w;
            int rSum = 0, gSum = 0, bSum = 0;
            for (int i = -radius; i <= radius; i++) {
                int cx = Math.max(0, Math.min(w - 1, i));
                int c = src[row + cx];
                rSum += (c >> 16) & 0xFF;
                gSum += (c >> 8) & 0xFF;
                bSum += c & 0xFF;
            }
            for (int x = 0; x < w; x++) {
                dst[row + x] = 0xFF000000 | ((rSum / span) << 16) | ((gSum / span) << 8) | (bSum / span);
                int removeX = Math.max(0, Math.min(w - 1, x - radius));
                int addX = Math.max(0, Math.min(w - 1, x + radius + 1));
                int cRem = src[row + removeX];
                int cAdd = src[row + addX];
                rSum += ((cAdd >> 16) & 0xFF) - ((cRem >> 16) & 0xFF);
                gSum += ((cAdd >> 8) & 0xFF) - ((cRem >> 8) & 0xFF);
                bSum += (cAdd & 0xFF) - (cRem & 0xFF);
            }
        }
    }

    private static void boxBlurVertical(int[] src, int[] dst, int w, int h, int radius) {
        int span = radius * 2 + 1;
        for (int x = 0; x < w; x++) {
            int rSum = 0, gSum = 0, bSum = 0;
            for (int i = -radius; i <= radius; i++) {
                int cy = Math.max(0, Math.min(h - 1, i));
                int c = src[cy * w + x];
                rSum += (c >> 16) & 0xFF;
                gSum += (c >> 8) & 0xFF;
                bSum += c & 0xFF;
            }
            for (int y = 0; y < h; y++) {
                dst[y * w + x] = 0xFF000000 | ((rSum / span) << 16) | ((gSum / span) << 8) | (bSum / span);
                int removeY = Math.max(0, Math.min(h - 1, y - radius));
                int addY = Math.max(0, Math.min(h - 1, y + radius + 1));
                int cRem = src[removeY * w + x];
                int cAdd = src[addY * w + x];
                rSum += ((cAdd >> 16) & 0xFF) - ((cRem >> 16) & 0xFF);
                gSum += ((cAdd >> 8) & 0xFF) - ((cRem >> 8) & 0xFF);
                bSum += (cAdd & 0xFF) - (cRem & 0xFF);
            }
        }
    }

    private static Bitmap renderCardBackground(
            int w, int h, Bitmap art, int albumColor, int contrastColor, boolean online, boolean sleeping) {
        final float r = 24f;
        Bitmap out = Bitmap.createBitmap(w, h, Bitmap.Config.ARGB_8888);
        Canvas canvas = new Canvas(out);
        RectF rect = new RectF(0, 0, w, h);

        Bitmap content = Bitmap.createBitmap(w, h, Bitmap.Config.ARGB_8888);
        Canvas cc = new Canvas(content);

        // Base dark surface
        Paint basePaint = new Paint(Paint.ANTI_ALIAS_FLAG);
        basePaint.setShader(new LinearGradient(
                0, 0, w, h,
                Color.rgb(18, 18, 24), Color.rgb(9, 9, 12), Shader.TileMode.CLAMP));
        cc.drawRect(rect, basePaint);

        // Smooth Gaussian-like blurred album cover backdrop
        if (art != null && !sleeping) {
            int blurH = Math.max(64, Math.round(108f * h / w));
            Bitmap blurred = smoothBlur(art, 108, blurH, 9);
            Paint artPaint = new Paint(Paint.ANTI_ALIAS_FLAG | Paint.FILTER_BITMAP_FLAG);
            artPaint.setAlpha(180);
            cc.drawBitmap(blurred, new Rect(0, 0, blurred.getWidth(), blurred.getHeight()), rect, artPaint);
            blurred.recycle();
        }

        // Dual atmospheric glow: Album RGB (top-left) + Contrast RGB (bottom-right)
        int topAlpha = sleeping ? 40 : (art != null ? 90 : 82);
        int botAlpha = sleeping ? 35 : (art != null ? 98 : 96);
        Paint glow1 = new Paint(Paint.ANTI_ALIAS_FLAG);
        glow1.setShader(new RadialGradient(
                w * 0.14f, h * 0.18f, w * 0.72f,
                withAlpha(albumColor, topAlpha), Color.TRANSPARENT, Shader.TileMode.CLAMP));
        cc.drawRect(rect, glow1);

        Paint glow2 = new Paint(Paint.ANTI_ALIAS_FLAG);
        glow2.setShader(new RadialGradient(
                w * 0.88f, h * 0.88f, w * 0.78f,
                withAlpha(contrastColor, botAlpha), Color.TRANSPARENT, Shader.TileMode.CLAMP));
        cc.drawRect(rect, glow2);

        // Smooth legibility scrim
        Paint scrim = new Paint(Paint.ANTI_ALIAS_FLAG);
        scrim.setShader(new LinearGradient(
                0, 0, 0, h,
                Color.argb(art != null ? 105 : 75, 8, 8, 12),
                Color.argb(art != null ? 175 : 150, 7, 7, 10),
                Shader.TileMode.CLAMP));
        cc.drawRect(rect, scrim);

        // Rounded clip
        Paint maskPaint = new Paint(Paint.ANTI_ALIAS_FLAG);
        maskPaint.setColor(Color.WHITE);
        canvas.drawRoundRect(rect, r, r, maskPaint);
        maskPaint.setXfermode(new PorterDuffXfermode(PorterDuff.Mode.SRC_IN));
        canvas.drawBitmap(content, 0, 0, maskPaint);
        content.recycle();

        // Crisp dual-color gradient border (Contrast RGB -> Album RGB)
        Paint border = new Paint(Paint.ANTI_ALIAS_FLAG);
        border.setStyle(Paint.Style.STROKE);
        border.setStrokeWidth(2.6f);
        int b1 = online ? withAlpha(contrastColor, sleeping ? 110 : 215) : Color.argb(120, 90, 90, 105);
        int b2 = online ? withAlpha(albumColor, sleeping ? 90 : 215) : Color.argb(110, 70, 70, 85);
        border.setShader(new LinearGradient(0, 0, w, h, b1, b2, Shader.TileMode.CLAMP));
        canvas.drawRoundRect(new RectF(1.4f, 1.4f, w - 1.4f, h - 1.4f), r - 1f, r - 1f, border);

        return out;
    }

    private static Bitmap renderHeroThumbnail(
            Bitmap art, int albumColor, int contrastColor, boolean showArt, boolean sleeping) {
        final int size = 96;
        final float r = 18f;
        Bitmap out = Bitmap.createBitmap(size, size, Bitmap.Config.ARGB_8888);
        Canvas canvas = new Canvas(out);
        RectF rect = new RectF(0, 0, size, size);

        if (showArt && art != null) {
            Bitmap scaled = Bitmap.createScaledBitmap(art, size, size, true);
            Paint p = new Paint(Paint.ANTI_ALIAS_FLAG | Paint.FILTER_BITMAP_FLAG);
            p.setShader(new BitmapShader(scaled, Shader.TileMode.CLAMP, Shader.TileMode.CLAMP));
            canvas.drawRoundRect(rect, r, r, p);
            scaled.recycle();
        } else {
            Paint bg = new Paint(Paint.ANTI_ALIAS_FLAG);
            bg.setShader(new LinearGradient(
                    0, 0, size, size,
                    withAlpha(albumColor, sleeping ? 55 : 95),
                    Color.rgb(15, 16, 22), Shader.TileMode.CLAMP));
            canvas.drawRoundRect(rect, r, r, bg);

            float cx = size / 2f;
            float cy = size / 2f;
            Paint disc = new Paint(Paint.ANTI_ALIAS_FLAG);
            disc.setColor(Color.rgb(20, 22, 28));
            canvas.drawCircle(cx, cy, 30f, disc);

            Paint ring = new Paint(Paint.ANTI_ALIAS_FLAG);
            ring.setStyle(Paint.Style.STROKE);
            ring.setStrokeWidth(4.5f);
            ring.setShader(new LinearGradient(
                    cx - 30, cy - 30, cx + 30, cy + 30,
                    withAlpha(contrastColor, sleeping ? 120 : 255),
                    withAlpha(albumColor, sleeping ? 100 : 255),
                    Shader.TileMode.CLAMP));
            canvas.drawCircle(cx, cy, 29f, ring);

            Paint groove = new Paint(Paint.ANTI_ALIAS_FLAG);
            groove.setStyle(Paint.Style.STROKE);
            groove.setStrokeWidth(1.8f);
            groove.setColor(Color.argb(90, 255, 255, 255));
            canvas.drawCircle(cx, cy, 19f, groove);

            Paint label = new Paint(Paint.ANTI_ALIAS_FLAG);
            label.setColor(withAlpha(contrastColor, sleeping ? 120 : 240));
            canvas.drawCircle(cx, cy, 10f, label);

            Paint hole = new Paint(Paint.ANTI_ALIAS_FLAG);
            hole.setColor(Color.rgb(12, 12, 16));
            canvas.drawCircle(cx, cy, 4f, hole);
        }

        Paint rim = new Paint(Paint.ANTI_ALIAS_FLAG);
        rim.setStyle(Paint.Style.STROKE);
        rim.setStrokeWidth(2.4f);
        rim.setShader(new LinearGradient(
                0, 0, size, size,
                withAlpha(contrastColor, sleeping ? 100 : 210),
                withAlpha(albumColor, sleeping ? 80 : 185),
                Shader.TileMode.CLAMP));
        canvas.drawRoundRect(new RectF(1.2f, 1.2f, size - 1.2f, size - 1.2f), r - 1f, r - 1f, rim);

        return out;
    }

    private static Bitmap renderPillBitmap(int w, int h, int tintColor, boolean active, Integer dotColor) {
        Bitmap out = Bitmap.createBitmap(w, h, Bitmap.Config.ARGB_8888);
        Canvas canvas = new Canvas(out);
        float r = h * 0.44f;
        RectF inset = new RectF(1.2f, 1.2f, w - 1.2f, h - 1.2f);

        Paint fill = new Paint(Paint.ANTI_ALIAS_FLAG);
        fill.setColor(active ? withAlpha(tintColor, 85) : Color.argb(58, 0, 0, 0));
        canvas.drawRoundRect(inset, r, r, fill);

        Paint stroke = new Paint(Paint.ANTI_ALIAS_FLAG);
        stroke.setStyle(Paint.Style.STROKE);
        stroke.setStrokeWidth(active ? 2.2f : 1.2f);
        stroke.setColor(active ? withAlpha(tintColor, 235) : Color.argb(58, 255, 255, 255));
        canvas.drawRoundRect(inset, r, r, stroke);

        if (dotColor != null) {
            float dotR = active ? 5.6f : 4.8f;
            float dx = 12f;
            float dy = h / 2f;
            Paint dot = new Paint(Paint.ANTI_ALIAS_FLAG);
            dot.setColor(dotColor | 0xFF000000);
            canvas.drawCircle(dx, dy, dotR, dot);
            if (active) {
                Paint halo = new Paint(Paint.ANTI_ALIAS_FLAG);
                halo.setStyle(Paint.Style.STROKE);
                halo.setStrokeWidth(1.4f);
                halo.setColor(Color.argb(215, 255, 255, 255));
                canvas.drawCircle(dx, dy, dotR + 1.1f, halo);
            }
        }
        return out;
    }

    private static int withAlpha(int rgb, int alpha) {
        return Color.argb(alpha, Color.red(rgb), Color.green(rgb), Color.blue(rgb));
    }

    private static int liftReadable(int rgb) {
        int r = Color.red(rgb);
        int g = Color.green(rgb);
        int b = Color.blue(rgb);
        double lum = 0.2126 * r + 0.7152 * g + 0.0722 * b;
        double blend = lum < 145 ? Math.min(0.62, (165 - lum) / 165.0) : 0.25;
        return Color.rgb(
                (int) Math.min(255, r + (255 - r) * blend),
                (int) Math.min(255, g + (255 - g) * blend),
                (int) Math.min(255, b + (255 - b) * blend)
        );
    }

    private static int parseRgb(JSONArray arr, int fallback) {
        if (arr == null || arr.length() < 3) {
            return fallback;
        }
        return Color.rgb(
                Math.max(0, Math.min(255, arr.optInt(0, Color.red(fallback)))),
                Math.max(0, Math.min(255, arr.optInt(1, Color.green(fallback)))),
                Math.max(0, Math.min(255, arr.optInt(2, Color.blue(fallback))))
        );
    }

    private static synchronized Bitmap fetchAlbumArtCached(String imageUrl) {
        if (imageUrl == null || imageUrl.trim().isEmpty()) {
            return null;
        }
        String clean = imageUrl.trim();
        if (clean.equals(cachedArtUrl) && cachedArtBitmap != null && !cachedArtBitmap.isRecycled()) {
            return cachedArtBitmap;
        }
        HttpURLConnection conn = null;
        try {
            URL url = new URL(clean);
            conn = (HttpURLConnection) url.openConnection();
            conn.setRequestMethod("GET");
            conn.setConnectTimeout(4000);
            conn.setReadTimeout(4000);
            if (conn.getResponseCode() < 200 || conn.getResponseCode() >= 300) {
                return null;
            }
            InputStream is = conn.getInputStream();
            Bitmap raw = BitmapFactory.decodeStream(is);
            is.close();
            if (raw == null) {
                return null;
            }
            Bitmap small = Bitmap.createScaledBitmap(raw, 180, 180, true);
            if (small != raw) {
                raw.recycle();
            }
            cachedArtUrl = clean;
            cachedArtBitmap = small;
            return small;
        } catch (Exception e) {
            return null;
        } finally {
            if (conn != null) {
                conn.disconnect();
            }
        }
    }

    public static WidgetSnapshot fetchSnapshot(Context context) {
        String baseUrl = getBaseUrl(context);
        String pin = getWebPin(context);
        HttpResult res = httpGet(baseUrl + "/api/widget", pin, 4500);
        if (res.code == 401) {
            return WidgetSnapshot.pinLocked();
        }
        if (res.body == null) {
            return WidgetSnapshot.offline();
        }
        try {
            JSONObject obj = new JSONObject(res.body);
            WidgetSnapshot s = new WidgetSnapshot();
            s.online = true;
            s.displayMode = obj.optString("display_mode", "default");
            s.effectiveMode = obj.optString("effective_mode", "");
            s.lyricsStyle = obj.optString("lyrics_style", "scroll");
            s.brightness = obj.optInt("brightness", 65);
            s.effectiveBrightness = obj.optInt("effective_brightness", s.brightness);
            s.nightDimEnabled = obj.optBoolean("night_dim_enabled", false);
            s.nightDimActive = obj.optBoolean("night_dim_active", false);
            s.sleeping = obj.optBoolean("sleeping", false);
            s.isPlaying = obj.optBoolean("is_playing", false);
            s.clockWeatherEnabled = obj.optBoolean("clock_weather_enabled", false);
            s.weatherTemp = obj.isNull("weather_temp") ? null : obj.optInt("weather_temp");
            s.weatherUnit = obj.optString("clock_weather_unit", "F");
            s.accentName = obj.optString("accent_name", "contrast");
            s.accentRgb = parseRgb(obj.optJSONArray("accent_rgb"), DEFAULT_CONTRAST_RGB);
            s.contrastRgb = parseRgb(obj.optJSONArray("contrast_accent_rgb"), DEFAULT_CONTRAST_RGB);
            s.albumRgb = parseRgb(obj.optJSONArray("album_accent_rgb"), DEFAULT_ALBUM_RGB);
            s.imageUrl = obj.isNull("image_url") ? "" : obj.optString("image_url", "");
            s.title = obj.optString("title", "");
            s.artist = obj.optString("artist", "");
            return s;
        } catch (Exception e) {
            return WidgetSnapshot.offline();
        }
    }

    private static class HttpResult {
        int code;
        String body;
        HttpResult(int code, String body) {
            this.code = code;
            this.body = body;
        }
    }

    private static HttpResult httpGet(String urlStr, String pin, int timeoutMs) {
        HttpURLConnection conn = null;
        try {
            URL url = new URL(urlStr);
            conn = (HttpURLConnection) url.openConnection();
            conn.setRequestMethod("GET");
            conn.setConnectTimeout(timeoutMs);
            conn.setReadTimeout(timeoutMs);
            conn.setUseCaches(false);
            if (pin != null && !pin.isEmpty()) {
                conn.setRequestProperty("X-Matrix-Pin", pin);
            }
            int code = conn.getResponseCode();
            if (code == 401) {
                return new HttpResult(401, null);
            }
            if (code < 200 || code >= 300) {
                return new HttpResult(code, null);
            }
            InputStream is = conn.getInputStream();
            BufferedReader br = new BufferedReader(new InputStreamReader(is, StandardCharsets.UTF_8));
            StringBuilder sb = new StringBuilder();
            String line;
            while ((line = br.readLine()) != null) {
                sb.append(line);
            }
            br.close();
            return new HttpResult(code, sb.toString());
        } catch (Exception e) {
            return new HttpResult(-1, null);
        } finally {
            if (conn != null) {
                conn.disconnect();
            }
        }
    }

    public static class WidgetSnapshot {
        public boolean online = false;
        public boolean pinRequired = false;
        public String displayMode = "default";
        public String effectiveMode = "";
        public String lyricsStyle = "scroll";
        public int brightness = 65;
        public int effectiveBrightness = 65;
        public boolean nightDimEnabled = false;
        public boolean nightDimActive = false;
        public boolean sleeping = false;
        public boolean isPlaying = false;
        public boolean clockWeatherEnabled = false;
        public Integer weatherTemp = null;
        public String weatherUnit = "F";
        public String accentName = "contrast";
        public int accentRgb = DEFAULT_CONTRAST_RGB;
        public int contrastRgb = DEFAULT_CONTRAST_RGB;
        public int albumRgb = DEFAULT_ALBUM_RGB;
        public String imageUrl = "";
        public String title = "";
        public String artist = "";

        public static WidgetSnapshot offline() {
            return new WidgetSnapshot();
        }

        public static WidgetSnapshot pinLocked() {
            WidgetSnapshot s = new WidgetSnapshot();
            s.pinRequired = true;
            return s;
        }

        public String buildTitle() {
            if (pinRequired) {
                return "PIN required";
            }
            if (!online) {
                return "SpotifyMatrix";
            }
            if (sleeping) {
                return "Sleeping";
            }
            if (isPlaying && !title.isEmpty()) {
                return title;
            }
            if (clockWeatherEnabled && weatherTemp != null) {
                return "Clock \u00b7 " + weatherTemp + "\u00b0" + weatherUnit;
            }
            return "SpotifyMatrix";
        }

        public String buildSubtitle() {
            if (pinRequired) {
                return "Tap widget to unlock";
            }
            if (!online) {
                return "Tap to open control panel";
            }
            if (sleeping) {
                return "Tap Wake or open panel";
            }
            if (isPlaying) {
                return artist.isEmpty() ? "Playing on Spotify" : artist;
            }
            return "Clock idle \u00b7 tap to open panel";
        }

        public String buildMeta() {
            if (pinRequired) {
                return "Enter PIN in app";
            }
            if (!online) {
                return "Offline \u00b7 check connection";
            }
            if (sleeping) {
                return "Display off";
            }
            String accentLabel;
            if ("auto".equals(accentName)) {
                accentLabel = "Album";
            } else if ("neon".equals(accentName)) {
                accentLabel = "Purple";
            } else if ("spotify".equals(accentName)) {
                accentLabel = "Green";
            } else if ("contrast".equals(accentName)) {
                accentLabel = "Contrast";
            } else {
                accentLabel = accentName;
            }
            return effectiveBrightness + "%" + (nightDimActive ? " Night" : "") + " \u00b7 " + accentLabel;
        }
    }
}
