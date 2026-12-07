package com.ugphone.setuphelper;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.content.Intent;
import android.content.pm.PackageInstaller;
import android.os.Bundle;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;

import java.io.IOException;

public class MainActivity extends Activity {
    private static final int SERVER_PORT = 18080;
    private LocalServer localServer;
    private WebView webView;

    @SuppressLint("SetJavaScriptEnabled")
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        SetupEngine engine = SetupEngine.getInstance(getApplicationContext());
        localServer = new LocalServer(getApplicationContext(), engine, SERVER_PORT);
        try {
            localServer.start();
        } catch (IOException e) {
            engine.addLog("Không thể mở cổng local " + SERVER_PORT + ": " + e.getMessage());
        }

        webView = new WebView(this);
        webView.setBackgroundColor(0xFF0B0F19);

        WebSettings ws = webView.getSettings();
        ws.setJavaScriptEnabled(true);
        ws.setDomStorageEnabled(true);
        ws.setCacheMode(WebSettings.LOAD_NO_CACHE);

        webView.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                String host = request.getUrl().getHost();
                return host != null && !"127.0.0.1".equals(host) && !"localhost".equals(host);
            }
        });

        setContentView(webView);
        webView.loadUrl("http://127.0.0.1:" + SERVER_PORT + "/");
        handleInstallCallback(getIntent());
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        handleInstallCallback(intent);
    }

    private void handleInstallCallback(Intent intent) {
        if (intent == null || !intent.hasExtra(PackageInstaller.EXTRA_STATUS)) {
            return;
        }
        int status = intent.getIntExtra(PackageInstaller.EXTRA_STATUS, -1);
        if (status == PackageInstaller.STATUS_PENDING_USER_ACTION) {
            @SuppressWarnings("deprecation")
            Intent confirmIntent = intent.getParcelableExtra(Intent.EXTRA_INTENT);
            if (confirmIntent != null) {
                try {
                    startActivity(confirmIntent);
                } catch (Exception ignored) {
                }
            }
        }
    }

    @Override
    public void onBackPressed() {
        if (webView != null && webView.canGoBack()) {
            webView.goBack();
        } else {
            super.onBackPressed();
        }
    }

    @Override
    protected void onDestroy() {
        if (isFinishing() && localServer != null) {
            localServer.stop();
        }
        super.onDestroy();
    }
}
