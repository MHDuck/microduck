package cn.microduck.controller;

import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.ConnectException;
import java.net.SocketTimeoutException;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.Locale;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/** Reads the existing duck console as text; downloaded HTML is never executed. */
final class WebEndpoint {
    static final int MAX_BYTES = 2 * 1024 * 1024;

    static final class Result {
        final int signallingPort;
        final Integer apiVersion;
        Result(int signallingPort, Integer apiVersion) {
            this.signallingPort = signallingPort;
            this.apiVersion = apiVersion;
        }
    }

    static Result discover(String host) throws IOException {
        return discover(host, url -> (HttpURLConnection)url.openConnection());
    }
    interface Connections { HttpURLConnection open(URL url) throws IOException; }
    static Result discover(String host, Connections connections) throws IOException {
        return read(connections.open(new URL("http://" + host + ":8080/")));
    }
    static boolean canFallback(Throwable error) {
        boolean transportFailure = false;
        for (Throwable cause = error; cause != null; cause = cause.getCause()) {
            if (cause instanceof SecurityException) return false;
            if (cause instanceof ConnectException || cause instanceof SocketTimeoutException) transportFailure = true;
        }
        return transportFailure;
    }

    static Result read(HttpURLConnection connection) throws IOException {
        connection.setConnectTimeout(5000);
        connection.setReadTimeout(10000);
        connection.setInstanceFollowRedirects(false);
        connection.setRequestMethod("GET");
        connection.setRequestProperty("Accept", "text/html, application/xhtml+xml");
        connection.setRequestProperty("Accept-Encoding", "identity");
        try {
            int status = connection.getResponseCode();
            if (status >= 300 && status < 400) throw new IOException("鸭子的 8080 网页入口发生重定向，请直接填写鸭子的 IPv4 地址");
            if (status < 200 || status >= 300) throw new IOException("鸭子的 8080 网页入口不可用（HTTP " + status + "）");
            String type = connection.getContentType();
            if (type != null && !type.toLowerCase(Locale.ROOT).contains("text/html") && !type.toLowerCase(Locale.ROOT).contains("application/xhtml+xml")) {
                throw new IOException("8080 入口返回的不是鸭子控制网页，请检查鸭子网页服务");
            }
            if (connection.getContentLengthLong() > MAX_BYTES) throw new IOException("鸭子的 8080 网页入口返回内容过大，无法连接");
            byte[] bytes;
            try (InputStream input = connection.getInputStream(); ByteArrayOutputStream output = new ByteArrayOutputStream()) {
                if (input == null) throw new IOException("鸭子的 8080 网页入口未返回内容");
                byte[] buffer = new byte[16384];
                int count;
                while ((count = input.read(buffer)) != -1) {
                    if (output.size() + count > MAX_BYTES) throw new IOException("鸭子的 8080 网页入口返回内容过大，无法连接");
                    output.write(buffer, 0, count);
                }
                bytes = output.toByteArray();
            }
            return parse(new String(bytes, StandardCharsets.UTF_8));
        } catch (SocketTimeoutException error) {
            throw new IOException("访问鸭子的 8080 网页入口超时；网页服务未响应或当前网络路径不可达", error);
        } catch (IOException error) {
            if (error.getMessage() != null && (error.getMessage().startsWith("鸭子的 8080") || error.getMessage().startsWith("8080 入口"))) throw error;
            throw new IOException("无法打开鸭子的 8080 网页入口；网页服务未响应或当前网络路径不可达", error);
        } finally {
            connection.disconnect();
        }
    }

    static Result parse(String html) throws IOException {
        Integer port = constant(html, "SERVED_PORT");
        if (port == null || port < 1 || port > 65535) throw new IOException("鸭子的 8080 网页入口未返回有效的控制端口，请检查鸭子网页服务版本");
        return new Result(port, constant(html, "SERVED_API"));
    }

    private static Integer constant(String html, String name) throws IOException {
        Pattern pattern = Pattern.compile("\\bconst\\s+" + name + "\\s*=\\s*Number\\(\\s*([\"'])([0-9]{1,9})\\1\\s*\\)");
        Matcher matcher = pattern.matcher(html);
        if (!matcher.find()) return null;
        int value = Integer.parseInt(matcher.group(2));
        if (matcher.find()) throw new IOException("鸭子的 8080 网页入口包含冲突的控制配置，请检查鸭子网页服务版本");
        return value;
    }
}
