package com.ugphone.setuphelper;

import android.content.Context;

import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.InetAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.nio.charset.StandardCharsets;
import java.util.HashMap;
import java.util.Locale;
import java.util.Map;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

public class LocalServer {
    private final Context context;
    private final SetupEngine engine;
    private final int port;
    private final ExecutorService pool = Executors.newCachedThreadPool();
    private volatile boolean running = false;
    private ServerSocket serverSocket;

    public LocalServer(Context context, SetupEngine engine, int port) {
        this.context = context.getApplicationContext();
        this.engine = engine;
        this.port = port;
    }

    public void start() throws IOException {
        if (running) return;
        serverSocket = new ServerSocket(port, 50, InetAddress.getByName("127.0.0.1"));
        running = true;
        pool.execute(new Runnable() {
            @Override
            public void run() {
                while (running && !serverSocket.isClosed()) {
                    try {
                        final Socket client = serverSocket.accept();
                        pool.execute(new Runnable() {
                            @Override
                            public void run() {
                                handleClient(client);
                            }
                        });
                    } catch (IOException ignored) {
                    }
                }
            }
        });
    }

    public void stop() {
        running = false;
        if (serverSocket != null) {
            try {
                serverSocket.close();
            } catch (IOException ignored) {
            }
        }
        pool.shutdownNow();
    }

    private void handleClient(Socket socket) {
        try (Socket s = socket) {
            s.setSoTimeout(10000);
            InputStream in = s.getInputStream();
            OutputStream out = s.getOutputStream();

            String requestLine = readLine(in);
            if (requestLine == null || requestLine.isEmpty()) return;

            String[] parts = requestLine.split(" ");
            if (parts.length < 2) return;
            String method = parts[0].toUpperCase(Locale.US);
            String rawPath = parts[1];
            int qIdx = rawPath.indexOf('?');
            String path = qIdx >= 0 ? rawPath.substring(0, qIdx) : rawPath;

            Map<String, String> headers = new HashMap<>();
            String hLine;
            while ((hLine = readLine(in)) != null && !hLine.isEmpty()) {
                int colon = hLine.indexOf(':');
                if (colon > 0) {
                    headers.put(hLine.substring(0, colon).trim().toLowerCase(Locale.US), hLine.substring(colon + 1).trim());
                }
            }

            String body = "";
            if ("POST".equals(method)) {
                int len = 0;
                String lenHdr = headers.get("content-length");
                if (lenHdr != null) {
                    try {
                        len = Math.min(1048576, Integer.parseInt(lenHdr));
                    } catch (NumberFormatException ignored) {
                    }
                }
                if (len > 0) {
                    byte[] buf = new byte[len];
                    int read = 0;
                    while (read < len) {
                        int n = in.read(buf, read, len - read);
                        if (n < 0) break;
                        read += n;
                    }
                    body = new String(buf, 0, read, StandardCharsets.UTF_8);
                }
            }

            if ("GET".equals(method)) {
                if ("/".equals(path) || "/openUI.html".equals(path)) {
                    byte[] html = readAsset("openUI.html");
                    sendResponse(out, 200, "text/html; charset=utf-8", html);
                } else if ("/api/status".equals(path)) {
                    sendJson(out, 200, engine.getStatusJson());
                } else if ("/api/clones".equals(path)) {
                    sendJson(out, 200, engine.getClonesJson());
                } else if ("/api/branches".equals(path)) {
                    sendJson(out, 200, engine.getBranchesJson());
                } else if ("/api/config".equals(path)) {
                    sendJson(out, 200, engine.getConfigJson());
                } else {
                    sendJson(out, 404, "{\"error\":\"Not found\"}");
                }
            } else if ("POST".equals(method)) {
                if ("/api/config".equals(path)) {
                    try {
                        String resp = engine.updateConfig(body);
                        sendJson(out, 200, resp);
                    } catch (Exception e) {
                        sendJson(out, 400, jsonError(e.getMessage()));
                    }
                } else if ("/api/action".equals(path)) {
                    try {
                        JSONObject json = new JSONObject(body.isEmpty() ? "{}" : body);
                        String type = json.optString("type", "").trim();
                        String value = json.has("value") && !json.isNull("value") ? String.valueOf(json.get("value")) : "";
                        if (type.isEmpty()) {
                            sendJson(out, 400, "{\"error\":\"Missing type\"}");
                        } else if (!engine.startAction(type, value)) {
                            sendJson(out, 409, "{\"error\":\"Hệ thống đang bận tác vụ khác.\"}");
                        } else {
                            sendJson(out, 202, "{\"ok\":true}");
                        }
                    } catch (Exception e) {
                        sendJson(out, 400, jsonError(e.getMessage()));
                    }
                } else {
                    sendJson(out, 404, "{\"error\":\"Not found\"}");
                }
            } else {
                sendJson(out, 405, "{\"error\":\"Method not allowed\"}");
            }
        } catch (Exception ignored) {
        }
    }

    private String readLine(InputStream in) throws IOException {
        ByteArrayOutputStream bos = new ByteArrayOutputStream();
        int prev = -1;
        int b;
        while ((b = in.read()) != -1) {
            if (b == '\n') {
                byte[] arr = bos.toByteArray();
                int len = arr.length;
                if (prev == '\r' && len > 0) len--;
                return new String(arr, 0, len, StandardCharsets.UTF_8);
            }
            bos.write(b);
            prev = b;
        }
        byte[] arr = bos.toByteArray();
        return arr.length == 0 ? null : new String(arr, StandardCharsets.UTF_8);
    }

    private byte[] readAsset(String name) throws IOException {
        try (InputStream is = context.getAssets().open(name);
             ByteArrayOutputStream bos = new ByteArrayOutputStream()) {
            byte[] buf = new byte[16384];
            int n;
            while ((n = is.read(buf)) >= 0) {
                bos.write(buf, 0, n);
            }
            return bos.toByteArray();
        }
    }

    private void sendJson(OutputStream out, int code, String json) throws IOException {
        sendResponse(out, code, "application/json; charset=utf-8", json.getBytes(StandardCharsets.UTF_8));
    }

    private String jsonError(String msg) {
        try {
            JSONObject o = new JSONObject();
            o.put("error", msg != null ? msg : "Unknown error");
            return o.toString();
        } catch (Exception e) {
            return "{\"error\":\"Error\"}";
        }
    }

    private void sendResponse(OutputStream out, int code, String contentType, byte[] body) throws IOException {
        String statusText = code == 200 ? "OK" : (code == 202 ? "Accepted" : (code == 400 ? "Bad Request" : (code == 409 ? "Conflict" : "Error")));
        String header = "HTTP/1.1 " + code + " " + statusText + "\r\n"
                + "Content-Type: " + contentType + "\r\n"
                + "Content-Length: " + body.length + "\r\n"
                + "Cache-Control: no-store\r\n"
                + "Connection: close\r\n\r\n";
        out.write(header.getBytes(StandardCharsets.US_ASCII));
        out.write(body);
        out.flush();
    }
}
