// AAT Bridge (Windows) — host bridge for the AI Agent Terminal CDP browser.
// Opens a visible Chrome/Edge window on this PC with the DevTools Protocol and
// proxies it to the container: listens on 127.0.0.1:9222 (docker: host.docker.internal:9222)
// and proxies to Chrome on 127.0.0.1:9223. Control endpoints: /_aat/ping, /_aat/status,
// /_aat/launch, /_aat/stop. Everything else is proxied to Chrome; JSON responses of
// /json, /json/version, /json/list, /json/new get 127.0.0.1:9223 rewritten to the Host
// so webSocketDebuggerUrl works from inside the container.
// Build: csc.exe /target:winexe /r:System.Management.dll Bridge.cs

using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Management;
using System.Net;
using System.Net.Sockets;
using System.Text;
using System.Threading;

namespace AatBridge
{
    internal static class Program
    {
        private static int _port = 9222;
        private static int _chromePort = 9223;
        private static string _profile = "";
        private static string _bind = "127.0.0.1";
        private static string _chrome = "";
        private static volatile Process _proc;
        // уникальный id этого запуска моста (приложение замечает перезапуск моста и поднимает окно)
        private static readonly string _instance = System.Diagnostics.Process.GetCurrentProcess().Id + "-" +
            (long)(DateTime.UtcNow - new DateTime(1970, 1, 1)).TotalSeconds;

        private static readonly object ChromeLock = new object();
        private static readonly Encoding Latin1 = Encoding.GetEncoding("ISO-8859-1");

        private static int Main(string[] args)
        {
            for (int i = 0; i < args.Length; i++)
            {
                string a = args[i];
                if (a == "--port" && i + 1 < args.Length) int.TryParse(args[++i], out _port);
                else if (a == "--chrome-port" && i + 1 < args.Length) int.TryParse(args[++i], out _chromePort);
                else if (a == "--bind" && i + 1 < args.Length) _bind = args[++i];
                else if (a == "--profile" && i + 1 < args.Length) _profile = args[++i];
                else if (a == "--chrome" && i + 1 < args.Length) _chrome = args[++i];
            }
            if (string.IsNullOrEmpty(_profile))
            {
                _profile = Path.Combine(
                    Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                    "ai-agent-terminal", "chrome-cdp-profile");
            }
            try { Directory.CreateDirectory(_profile); } catch { }
            _chrome = ResolveChrome(_chrome);

            var listeners = new List<TcpListener>();
            foreach (string part in _bind.Split(','))
            {
                string addr = part.Trim();
                if (addr.Length == 0) continue;
                try
                {
                    IPAddress ip = IPAddress.Parse(addr);
                    var l = new TcpListener(ip, _port);
                    l.Start();
                    listeners.Add(l);
                }
                catch (Exception ex)
                {
                    try
                    {
                        string log = Path.Combine(Path.GetTempPath(), "aat-bridge.log");
                        File.AppendAllText(log, DateTime.Now.ToString("s") + " bind " + addr + ":" + _port +
                            " failed: " + ex.Message + "\r\n");
                    }
                    catch { }
                }
            }
            if (listeners.Count == 0) return 1;
            foreach (TcpListener l in listeners)
            {
                TcpListener cap = l;
                var t = new Thread(delegate() { AcceptLoop(cap); });
                t.IsBackground = true;
                t.Start();
            }
            Thread.Sleep(Timeout.Infinite);
            return 0;
        }

        // ------------------------------------------------------------------
        // Chrome discovery / launch / stop
        // ------------------------------------------------------------------

        private static string ResolveChrome(string given)
        {
            if (!string.IsNullOrEmpty(given) && File.Exists(given)) return given;
            string pf = Environment.GetFolderPath(Environment.SpecialFolder.ProgramFiles);
            string pf86 = Environment.GetFolderPath(Environment.SpecialFolder.ProgramFilesX86);
            string lad = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            string[] cands = new string[]
            {
                Path.Combine(pf, @"Google\Chrome\Application\chrome.exe"),
                Path.Combine(pf86, @"Google\Chrome\Application\chrome.exe"),
                Path.Combine(lad, @"Google\Chrome\Application\chrome.exe"),
                Path.Combine(pf86, @"Microsoft\Edge\Application\msedge.exe"),
                Path.Combine(pf, @"Microsoft\Edge\Application\msedge.exe"),
                Path.Combine(lad, @"Microsoft\Edge\Application\msedge.exe")
            };
            foreach (string c in cands)
            {
                if (File.Exists(c)) return c;
            }
            return "";
        }

        private static string ProbeCdp()
        {
            try
            {
                var req = (HttpWebRequest)WebRequest.Create("http://127.0.0.1:" + _chromePort + "/json/version");
                req.Timeout = 1500;
                req.ReadWriteTimeout = 1500;
                req.Proxy = null;
                using (var r = (HttpWebResponse)req.GetResponse())
                using (Stream s = r.GetResponseStream())
                using (var rd = new StreamReader(s, Encoding.UTF8))
                {
                    string body = rd.ReadToEnd();
                    if (body.IndexOf("webSocketDebuggerUrl", StringComparison.Ordinal) < 0) return null;
                    int bi = body.IndexOf("\"Browser\"", StringComparison.Ordinal);
                    if (bi >= 0)
                    {
                        int q1 = body.IndexOf('"', bi + 9);
                        int q2 = q1 >= 0 ? body.IndexOf('"', q1 + 1) : -1;
                        if (q1 >= 0 && q2 > q1) return body.Substring(q1 + 1, q2 - q1 - 1);
                    }
                    return "Chrome";
                }
            }
            catch { }
            return null;
        }

        private static int[] FindPids()
        {
            var list = new List<int>();
            try
            {
                using (var searcher = new ManagementObjectSearcher(
                    "SELECT ProcessId, CommandLine FROM Win32_Process WHERE Name='chrome.exe' OR Name='msedge.exe'"))
                {
                    foreach (ManagementBaseObject b in searcher.Get())
                    {
                        var mo = (ManagementObject)b;
                        try
                        {
                            string cmd = Convert.ToString(mo["CommandLine"]) ?? "";
                            if (cmd.IndexOf(_profile, StringComparison.OrdinalIgnoreCase) >= 0)
                                list.Add(Convert.ToInt32(mo["ProcessId"]));
                        }
                        catch { }
                        finally
                        {
                            try { mo.Dispose(); } catch { }
                        }
                    }
                }
            }
            catch { }
            return list.ToArray();
        }

        private static Dictionary<string, object> Error(string msg)
        {
            var d = new Dictionary<string, object>();
            d["ok"] = false;
            d["bridge"] = true;
            d["error"] = msg;
            return d;
        }

        private static Dictionary<string, object> Status()
        {
            string browser = ProbeCdp();
            bool running = browser != null;
            int pid = 0;
            Process p = _proc;
            try { if (p != null && !p.HasExited) pid = p.Id; } catch { }
            if (running && pid == 0)
            {
                int[] pids = FindPids();
                if (pids.Length > 0) pid = pids[0];
            }
            var d = new Dictionary<string, object>();
            d["ok"] = true;
            d["bridge"] = true;
            d["instance"] = _instance;
            d["platform"] = "windows";
            d["running"] = running;
            d["pid"] = pid;
            d["port"] = _chromePort;
            d["profile"] = _profile;
            d["chrome"] = _chrome;
            d["browser"] = browser ?? "";
            return d;
        }

        private static Dictionary<string, object> Launch(string url)
        {
            lock (ChromeLock)
            {
                if (ProbeCdp() != null) return Status();
                if (string.IsNullOrEmpty(_chrome) || !File.Exists(_chrome)) _chrome = ResolveChrome(_chrome);
                if (string.IsNullOrEmpty(_chrome))
                    return Error("Chrome/Edge not found on this computer (install Google Chrome)");
                try { Directory.CreateDirectory(_profile); } catch { }
                var psi = new ProcessStartInfo();
                psi.FileName = _chrome;
                psi.Arguments = "--remote-debugging-port=" + _chromePort +
                    " --remote-debugging-address=127.0.0.1" +
                    " --user-data-dir=\"" + _profile + "\"" +
                    " --no-first-run --no-default-browser-check --window-size=1500,950" +
                    // без URL Chrome/Edge откроет обычную новую вкладку
                    (string.IsNullOrEmpty(url) ? "" : " \"" + url.Replace("\"", "") + "\"");
                psi.UseShellExecute = false;
                try { _proc = Process.Start(psi); }
                catch (Exception ex) { return Error("failed to start the browser: " + ex.Message); }
                DateTime deadline = DateTime.UtcNow.AddSeconds(25);
                while (DateTime.UtcNow < deadline)
                {
                    if (ProbeCdp() != null) return Status();
                    bool exited = false;
                    try { Process p = _proc; exited = p != null && p.HasExited; } catch { }
                    if (exited)
                    {
                        Thread.Sleep(700);
                        if (ProbeCdp() != null) return Status();
                        return Error("the browser exited right after launch");
                    }
                    Thread.Sleep(300);
                }
                return Error("the browser did not open the CDP port in 25 seconds");
            }
        }

        private static Dictionary<string, object> Stop()
        {
            lock (ChromeLock)
            {
                int[] pids = FindPids();
                if (pids.Length == 0)
                {
                    Process p = _proc;
                    try
                    {
                        if (p != null && !p.HasExited) pids = new int[] { p.Id };
                    }
                    catch { }
                }
                foreach (int pid in pids)
                {
                    try { Process.GetProcessById(pid).Kill(); } catch { }
                }
                DateTime deadline = DateTime.UtcNow.AddSeconds(5);
                while (DateTime.UtcNow < deadline)
                {
                    if (ProbeCdp() == null) break;
                    Thread.Sleep(300);
                }
                if (ProbeCdp() != null) return Error("the browser did not close");
                _proc = null;
                var d = new Dictionary<string, object>();
                d["ok"] = true;
                d["bridge"] = true;
                d["running"] = false;
                d["port"] = _chromePort;
                return d;
            }
        }

        // ------------------------------------------------------------------
        // HTTP server
        // ------------------------------------------------------------------

        private static void AcceptLoop(TcpListener l)
        {
            while (true)
            {
                TcpClient c;
                try { c = l.AcceptTcpClient(); }
                catch { break; }
                ThreadPool.QueueUserWorkItem(delegate { Handle(c); });
            }
        }

        private static void Handle(TcpClient client)
        {
            try
            {
                client.NoDelay = true;
                NetworkStream ns = client.GetStream();
                ns.ReadTimeout = 30000;
                byte[] headBuf = ReadHead(ns);
                if (headBuf == null) { client.Close(); return; }
                string head = Latin1.GetString(headBuf, 0, headBuf.Length - 4);
                string[] lines = head.Split(new string[] { "\r\n" }, StringSplitOptions.None);
                string[] first = lines[0].Split(' ');
                if (first.Length < 2) { client.Close(); return; }
                string method = first[0].ToUpperInvariant();
                string path = first[1];
                var headers = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
                for (int i = 1; i < lines.Length; i++)
                {
                    int idx = lines[i].IndexOf(':');
                    if (idx > 0)
                        headers[lines[i].Substring(0, idx).Trim().ToLowerInvariant()] = lines[i].Substring(idx + 1).Trim();
                }
                int cl = 0;
                string cls;
                if (headers.TryGetValue("content-length", out cls)) int.TryParse(cls, out cl);
                byte[] body = new byte[0];
                if (cl > 0)
                {
                    body = new byte[cl];
                    int got = 0;
                    while (got < cl)
                    {
                        int n = ns.Read(body, got, cl - got);
                        if (n <= 0) break;
                        got += n;
                    }
                }
                string p = path.Split('?')[0];
                if (p.StartsWith("/_aat/"))
                {
                    Control(client, p, body);
                    return;
                }
                Proxy(client, headBuf, headers, body, p);
            }
            catch
            {
                try { client.Close(); } catch { }
            }
        }

        private static byte[] ReadHead(NetworkStream ns)
        {
            var ms = new MemoryStream();
            int a = -1, b1 = -1, c1 = -1, d1 = -1;
            while (ms.Length < 65536)
            {
                int b = ns.ReadByte();
                if (b < 0) return null;
                ms.WriteByte((byte)b);
                a = b1; b1 = c1; c1 = d1; d1 = b;
                if (a == '\r' && b1 == '\n' && c1 == '\r' && d1 == '\n') return ms.ToArray();
            }
            return null;
        }

        private static void Control(TcpClient client, string path, byte[] body)
        {
            string name = path.Substring("/_aat/".Length);
            Dictionary<string, object> res;
            if (name == "ping")
            {
                res = new Dictionary<string, object>();
                res["ok"] = true;
                res["bridge"] = true;
                res["instance"] = _instance;
                res["platform"] = "windows";
                res["port"] = _chromePort;
            }
            else if (name == "status") res = Status();
            else if (name == "launch")
            {
                string url = "";
                if (body.Length > 0)
                {
                    try
                    {
                        string s = Encoding.UTF8.GetString(body);
                        int i = s.IndexOf("\"url\"", StringComparison.Ordinal);
                        if (i >= 0)
                        {
                            int colon = s.IndexOf(':', i);
                            int q1 = colon >= 0 ? s.IndexOf('"', colon) : -1;
                            int q2 = q1 >= 0 ? s.IndexOf('"', q1 + 1) : -1;
                            if (q1 >= 0 && q2 > q1) url = s.Substring(q1 + 1, q2 - q1 - 1);
                        }
                    }
                    catch { }
                }
                res = Launch(url);
            }
            else if (name == "stop") res = Stop();
            else res = Error("unknown bridge method");
            Respond(client, 200, res);
        }

        private static string Esc(string s)
        {
            if (s == null) return "";
            var sb = new StringBuilder(s.Length + 8);
            foreach (char ch in s)
            {
                if (ch == '"' || ch == '\\') sb.Append('\\').Append(ch);
                else if (ch == '\n') sb.Append("\\n");
                else if (ch == '\r') sb.Append("\\r");
                else if (ch == '\t') sb.Append("\\t");
                else if (ch < 32) sb.Append("\\u").Append(((int)ch).ToString("x4"));
                else sb.Append(ch);
            }
            return sb.ToString();
        }

        private static string Json(Dictionary<string, object> d)
        {
            var sb = new StringBuilder();
            sb.Append('{');
            bool first = true;
            foreach (KeyValuePair<string, object> kv in d)
            {
                if (!first) sb.Append(',');
                first = false;
                sb.Append('"').Append(Esc(kv.Key)).Append("\":");
                object v = kv.Value;
                if (v == null) sb.Append("null");
                else if (v is bool) sb.Append(((bool)v) ? "true" : "false");
                else if (v is int) sb.Append(((int)v).ToString());
                else if (v is long) sb.Append(((long)v).ToString());
                else sb.Append('"').Append(Esc(Convert.ToString(v))).Append('"');
            }
            sb.Append('}');
            return sb.ToString();
        }

        private static void Respond(TcpClient client, int code, Dictionary<string, object> obj)
        {
            string reason = code == 200 ? "OK" : (code == 503 ? "Service Unavailable" : "OK");
            try
            {
                byte[] js = Encoding.UTF8.GetBytes(Json(obj));
                string head = "HTTP/1.1 " + code + " " + reason + "\r\n" +
                              "Content-Type: application/json; charset=utf-8\r\n" +
                              "Content-Length: " + js.Length + "\r\n" +
                              "Connection: close\r\nCache-Control: no-store\r\n\r\n";
                byte[] hb = Encoding.ASCII.GetBytes(head);
                NetworkStream ns = client.GetStream();
                ns.Write(hb, 0, hb.Length);
                ns.Write(js, 0, js.Length);
                ns.Flush();
            }
            catch { }
            finally
            {
                try { client.Close(); } catch { }
            }
        }

        private static void Error503(TcpClient client)
        {
            Respond(client, 503, Error("browser not running"));
        }

        private static void Pipe(TcpClient a, TcpClient b)
        {
            try
            {
                NetworkStream sa = a.GetStream();
                NetworkStream sb = b.GetStream();
                byte[] buf = new byte[65536];
                while (true)
                {
                    int n = sa.Read(buf, 0, buf.Length);
                    if (n <= 0) break;
                    sb.Write(buf, 0, n);
                    sb.Flush();
                }
            }
            catch { }
            finally
            {
                try { a.Close(); } catch { }
                try { b.Close(); } catch { }
            }
        }

        private static void Proxy(TcpClient client, byte[] headBuf, Dictionary<string, string> headers,
                                  byte[] body, string path)
        {
            string upgrade;
            bool isWs = headers.TryGetValue("upgrade", out upgrade) &&
                        upgrade.ToLowerInvariant().Contains("websocket");
            bool rewrite = !isWs && (path == "/json" || path == "/json/version" ||
                                     path == "/json/list" || path == "/json/new");
            TcpClient up = null;
            try
            {
                up = new TcpClient();
                up.NoDelay = true;
                IAsyncResult ar = up.BeginConnect("127.0.0.1", _chromePort, null, null);
                if (!ar.AsyncWaitHandle.WaitOne(4000)) throw new Exception("connect timeout");
                up.EndConnect(ar);
            }
            catch
            {
                try { if (up != null) up.Close(); } catch { }
                if (isWs) { try { client.Close(); } catch { } return; }
                Error503(client);
                return;
            }
            try
            {
                NetworkStream ups = up.GetStream();
                ups.Write(headBuf, 0, headBuf.Length);
                if (body.Length > 0) ups.Write(body, 0, body.Length);
                ups.Flush();
                if (rewrite)
                {
                    ProxyRewrite(up, ups, client, headers);
                    return;
                }
                NetworkStream cs = client.GetStream();
                cs.ReadTimeout = Timeout.Infinite;
                ups.ReadTimeout = Timeout.Infinite;
                TcpClient capUp = up;
                TcpClient capCl = client;
                var t = new Thread(delegate() { Pipe(capCl, capUp); });
                t.IsBackground = true;
                t.Start();
                Pipe(capUp, capCl);
            }
            catch
            {
                try { up.Close(); } catch { }
                try { client.Close(); } catch { }
            }
        }

        private static int FindHeadEnd(byte[] data)
        {
            for (int i = 0; i + 3 < data.Length; i++)
            {
                if (data[i] == '\r' && data[i + 1] == '\n' && data[i + 2] == '\r' && data[i + 3] == '\n')
                    return i;
            }
            return -1;
        }

        private static void ProxyRewrite(TcpClient up, NetworkStream ups, TcpClient client,
                                         Dictionary<string, string> reqHeaders)
        {
            try
            {
                ups.ReadTimeout = 15000;
                var ms = new MemoryStream();
                byte[] buf = new byte[65536];
                int headerEnd = -1;
                while (headerEnd < 0)
                {
                    int n = ups.Read(buf, 0, buf.Length);
                    if (n <= 0) break;
                    ms.Write(buf, 0, n);
                    headerEnd = FindHeadEnd(ms.ToArray());
                }
                byte[] all = ms.ToArray();
                if (headerEnd < 0) { Error503(client); return; }
                string head = Latin1.GetString(all, 0, headerEnd);
                string[] lines = head.Split(new string[] { "\r\n" }, StringSplitOptions.None);
                int contentLen = -1;
                for (int i = 1; i < lines.Length; i++)
                {
                    int idx = lines[i].IndexOf(':');
                    if (idx > 0 && lines[i].Substring(0, idx).Trim().Equals("content-length", StringComparison.OrdinalIgnoreCase))
                        int.TryParse(lines[i].Substring(idx + 1).Trim(), out contentLen);
                }
                int bodyStart = headerEnd + 4;
                if (contentLen < 0 || all.Length > bodyStart + 4 * 1024 * 1024)
                {
                    NetworkStream c0 = client.GetStream();
                    c0.Write(all, 0, all.Length);
                    c0.Flush();
                    TcpClient capUp = up;
                    TcpClient capCl = client;
                    Pipe(capUp, capCl);
                    return;
                }
                var bodyMs = new MemoryStream();
                bodyMs.Write(all, bodyStart, Math.Max(0, all.Length - bodyStart));
                while (bodyMs.Length < contentLen)
                {
                    int n = ups.Read(buf, 0, buf.Length);
                    if (n <= 0) break;
                    bodyMs.Write(buf, 0, n);
                }
                byte[] body = bodyMs.ToArray();
                if (body.Length > contentLen)
                {
                    byte[] t = new byte[contentLen];
                    Array.Copy(body, t, contentLen);
                    body = t;
                }
                string txt = Encoding.UTF8.GetString(body);
                string host;
                if (!reqHeaders.TryGetValue("host", out host) || string.IsNullOrEmpty(host))
                {
                    IPEndPoint ep = client.Client.LocalEndPoint as IPEndPoint;
                    host = ep != null ? ep.Address.ToString() + ":" + ep.Port : ("127.0.0.1:" + _chromePort);
                }
                txt = txt.Replace("127.0.0.1:" + _chromePort, host).Replace("localhost:" + _chromePort, host);
                byte[] nb = Encoding.UTF8.GetBytes(txt);
                var sb = new StringBuilder();
                sb.Append(lines[0]).Append("\r\n");
                for (int i = 1; i < lines.Length; i++)
                {
                    string ln = lines[i];
                    if (ln.Length == 0) continue;
                    int idx = ln.IndexOf(':');
                    string k = idx > 0 ? ln.Substring(0, idx).Trim().ToLowerInvariant() : "";
                    if (k == "content-length" || k == "connection" || k == "transfer-encoding") continue;
                    sb.Append(ln).Append("\r\n");
                }
                sb.Append("Content-Length: ").Append(nb.Length).Append("\r\n");
                sb.Append("Connection: close\r\n\r\n");
                byte[] hb = Latin1.GetBytes(sb.ToString());
                NetworkStream cs = client.GetStream();
                cs.Write(hb, 0, hb.Length);
                cs.Write(nb, 0, nb.Length);
                cs.Flush();
                client.Close();
            }
            catch
            {
                try { client.Close(); } catch { }
            }
            finally
            {
                try { up.Close(); } catch { }
            }
        }
    }
}
