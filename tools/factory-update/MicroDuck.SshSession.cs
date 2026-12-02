using System;
using System.Diagnostics;
using System.IO;
using System.IO.Pipes;
using System.Runtime.InteropServices;
using System.Security;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading.Tasks;

namespace MicroDuck
{
    public static class SshSession
    {
        public static int Main(string[] args)
        {
            string pipeName = Environment.GetEnvironmentVariable("MICRODUCK_ASKPASS_PIPE");
            string promptKind = Environment.GetEnvironmentVariable("SSH_ASKPASS_PROMPT");
            if (args.Length != 1 || !Console.IsOutputRedirected ||
                !Regex.IsMatch(pipeName ?? "", "\\Amicroduck-askpass-[0-9a-f]{32}\\z") ||
                promptKind == "none" || promptKind == "confirm" ||
                args[0].IndexOf("password", StringComparison.OrdinalIgnoreCase) < 0)
            {
                return 1;
            }

            try
            {
                using (var pipe = new NamedPipeClientStream(".", pipeName, PipeDirection.In))
                using (Stream output = Console.OpenStandardOutput())
                {
                    pipe.Connect(5000);
                    pipe.CopyTo(output);
                }
                return 0;
            }
            catch (IOException)
            {
                return 1;
            }
            catch (TimeoutException)
            {
                return 1;
            }
        }

        public static int Run(string ssh, string helper, string board, string script, string[] payload, SecureString password)
        {
            if (!Regex.IsMatch(board, "\\A[a-zA-Z0-9_][a-zA-Z0-9_-]*@[a-zA-Z0-9][a-zA-Z0-9.-]*\\z"))
            {
                throw new ArgumentException("Expected an SSH target in user@host form.");
            }

            string pipeName = "microduck-askpass-" + Guid.NewGuid().ToString("N");
            var pipeSecurity = new PipeSecurity();
            using (WindowsIdentity identity = WindowsIdentity.GetCurrent())
            {
                pipeSecurity.AddAccessRule(new PipeAccessRule(identity.User, PipeAccessRights.FullControl, AccessControlType.Allow));
            }

            string encodedScript = Convert.ToBase64String(Encoding.UTF8.GetBytes(script));
            var start = new ProcessStartInfo(ssh);
            start.Arguments = "-T -o StrictHostKeyChecking=accept-new -o NumberOfPasswordPrompts=1 " +
                "-o ConnectTimeout=10 -o ServerAliveInterval=15 -o ServerAliveCountMax=4 " +
                board + " \"sh -c \\\"$(echo " + encodedScript + " | base64 -d)\\\"\"";
            start.UseShellExecute = false;
            start.RedirectStandardInput = true;
            start.WorkingDirectory = Path.GetDirectoryName(helper);
            start.EnvironmentVariables["SSH_ASKPASS"] = ".\\" + Path.GetFileName(helper);
            start.EnvironmentVariables["SSH_ASKPASS_REQUIRE"] = "force";
            start.EnvironmentVariables.Remove("SSH_ASKPASS_PROMPT");
            start.EnvironmentVariables["MICRODUCK_ASKPASS_PIPE"] = pipeName;

            byte[] secret = EncodePassword(password);
            try
            {
                using (var pipe = new NamedPipeServerStream(pipeName, PipeDirection.Out, 1,
                    PipeTransmissionMode.Byte, PipeOptions.Asynchronous, 0, 0, pipeSecurity))
                using (Process process = Process.Start(start))
                {
                    Task askpass = Task.Run(() => AnswerPasswordRequest(pipe, secret));
                    try
                    {
                        using (StreamWriter writer = process.StandardInput)
                        {
                            Stream input = writer.BaseStream;
                            input.WriteByte(10);
                            input.Write(secret, 0, secret.Length);
                            input.WriteByte(10);
                            foreach (string path in payload)
                            {
                                using (FileStream file = File.OpenRead(path))
                                {
                                    file.CopyTo(input);
                                }
                            }
                        }
                        process.WaitForExit();
                        return process.ExitCode;
                    }
                    catch (IOException)
                    {
                        if (process.WaitForExit(5000) && process.ExitCode != 0)
                        {
                            return process.ExitCode;
                        }
                        throw;
                    }
                    finally
                    {
                        if (!process.HasExited)
                        {
                            process.Kill();
                        }
                        pipe.Dispose();
                        askpass.GetAwaiter().GetResult();
                    }
                }
            }
            finally
            {
                Array.Clear(secret, 0, secret.Length);
            }
        }

        private static byte[] EncodePassword(SecureString password)
        {
            var chars = new char[password.Length];
            IntPtr buffer = Marshal.SecureStringToGlobalAllocUnicode(password);
            try
            {
                Marshal.Copy(buffer, chars, 0, chars.Length);
                if (chars.Length == 0 || Array.IndexOf(chars, '\0') >= 0 || Array.IndexOf(chars, '\r') >= 0 ||
                    Array.IndexOf(chars, '\n') >= 0 || Encoding.UTF8.GetByteCount(chars) > 1022)
                {
                    throw new ArgumentException("Invalid password length or character.");
                }
                return Encoding.UTF8.GetBytes(chars);
            }
            finally
            {
                Array.Clear(chars, 0, chars.Length);
                Marshal.ZeroFreeGlobalAllocUnicode(buffer);
            }
        }

        private static void AnswerPasswordRequest(NamedPipeServerStream pipe, byte[] secret)
        {
            try
            {
                pipe.WaitForConnection();
                pipe.Write(secret, 0, secret.Length);
                pipe.WriteByte(10);
            }
            catch (IOException)
            {
            }
            catch (ObjectDisposedException)
            {
            }
            finally
            {
                pipe.Dispose();
            }
        }
    }
}
