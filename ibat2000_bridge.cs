using System;
using System.Runtime.InteropServices;
using System.Threading;
using System.Globalization;

internal static class Ibat2000Bridge
{
    [DllImport("IBAT2000_CTRL.dll", CallingConvention = CallingConvention.Cdecl)]
    private static extern int IoT_Ctrl_OpenComDevice(byte comPortId, uint baudRate);
    [DllImport("IBAT2000_CTRL.dll", CallingConvention = CallingConvention.Cdecl)]
    private static extern int IoT_Ctrl_WriteCom(byte comPortId, byte[] buffer, ushort length);
    [DllImport("IBAT2000_CTRL.dll", CallingConvention = CallingConvention.Cdecl)]
    private static extern int IoT_Ctrl_CloseComDevice(byte comPortId);
    [DllImport("IBAT2000_CTRL.dll", CallingConvention = CallingConvention.Cdecl)]
    private static extern int IBAT2000_API_InitContext(byte deviceId, ref byte bootFlag, ref ushort deviceAddress);
    [DllImport("IBAT2000_CTRL.dll", CallingConvention = CallingConvention.Cdecl)]
    private static extern int IBAT2000_API_EpcTagInventory(byte deviceId, byte standard, byte format, ushort durationMs);
    [DllImport("IBAT2000_CTRL.dll", CallingConvention = CallingConvention.Cdecl)]
    private static extern int IBAT2000_API_EpcStopInventory(byte deviceId);
    [DllImport("IBAT2000_CTRL.dll", CallingConvention = CallingConvention.Cdecl)]
    private static extern int IBAT2000_API_GetInventoryData(byte deviceId, ref byte inventoryConfig, IntPtr tagInfoBuffer, ref int tagCount, ref byte inventoryEnd);

    [StructLayout(LayoutKind.Sequential)]
    private struct TagInfo
    {
        public int dataLength;
        [MarshalAs(UnmanagedType.ByValArray, SizeConst = 512)] public byte[] tagData;
        public short wideBandRssi;
        public short narrowBandRssi;
        public uint frequency;
        public byte tidLength;
        [MarshalAs(UnmanagedType.ByValArray, SizeConst = 64)] public byte[] tidData;
        public byte antenna;
        public byte userLength;
        [MarshalAs(UnmanagedType.ByValArray, SizeConst = 256)] public byte[] userData;
    }

    private static readonly object outputLock = new object();
    private static volatile bool running = true;
    private static volatile bool paused = false;
    private static byte deviceId = 0;
    private static int comPortId;

    private static void Emit(string json)
    {
        lock (outputLock)
        {
            Console.WriteLine(json);
            Console.Out.Flush();
        }
    }

    private static string Hex(byte[] data, int count)
    {
        if (data == null || count <= 0) return "";
        count = Math.Min(count, data.Length);
        char[] chars = new char[count * 2];
        const string alphabet = "0123456789ABCDEF";
        for (int i = 0; i < count; i++)
        {
            chars[i * 2] = alphabet[data[i] >> 4];
            chars[i * 2 + 1] = alphabet[data[i] & 15];
        }
        return new string(chars);
    }

    private static bool Connect(string portName, uint baud)
    {
        string digits = portName.Trim().ToUpperInvariant();
        if (digits.StartsWith("COM", StringComparison.Ordinal)) digits = digits.Substring(3);
        if (!Int32.TryParse(digits, NumberStyles.Integer, CultureInfo.InvariantCulture, out comPortId) || comPortId < 1)
        {
            Emit("{\"type\":\"status\",\"connected\":false,\"message\":\"Invalid COM port name.\"}");
            return false;
        }

        int result = -1;
        byte[] wake = new byte[] { 0x5A };
        byte port = (byte)comPortId;
        for (int attempt = 0; attempt < 5; attempt++)
        {
            result = IoT_Ctrl_OpenComDevice(port, baud);
            if (result == 0)
            {
                IoT_Ctrl_WriteCom(port, wake, 1);
                Thread.Sleep(30);
                break;
            }
            Thread.Sleep(30);
        }
        if (result != 0)
        {
            Emit("{\"type\":\"status\",\"connected\":false,\"message\":\"Could not open COM port. Check the port number, baud rate, and that no other app is using it.\"}");
            return false;
        }

        byte bootFlag = 0;
        ushort deviceAddress = 0;
        for (int attempt = 0; attempt < 4; attempt++)
        {
            result = IBAT2000_API_InitContext(deviceId, ref bootFlag, ref deviceAddress);
            if (result == 0) break;
            Thread.Sleep(10);
        }
        if (result != 0)
        {
            IoT_Ctrl_CloseComDevice((byte)comPortId);
            Emit("{\"type\":\"status\",\"connected\":false,\"message\":\"COM opened, but IBAT2000 InitContext failed. Confirm this is the matching IBAT2000 reader and baud rate.\"}");
            return false;
        }

        result = IBAT2000_API_EpcTagInventory(deviceId, 0, 0x04, 0);
        if (result != 0)
        {
            IoT_Ctrl_CloseComDevice((byte)comPortId);
            Emit("{\"type\":\"status\",\"connected\":false,\"message\":\"IBAT2000 connected, but EPC inventory could not start.\"}");
            return false;
        }
        Emit("{\"type\":\"status\",\"connected\":true,\"message\":\"IBAT2000 connected on " + portName + " @ " + baud.ToString(CultureInfo.InvariantCulture) + " baud · inventory running\"}");
        return true;
    }

    private static void ReadCommands()
    {
        while (running)
        {
            string command = Console.ReadLine();
            if (command == null || command == "quit")
            {
                running = false;
                break;
            }
            if (command == "pause")
            {
                paused = true;
                IBAT2000_API_EpcStopInventory(deviceId);
            }
            else if (command == "resume")
            {
                if (IBAT2000_API_EpcTagInventory(deviceId, 0, 0x04, 0) == 0) paused = false;
            }
        }
    }

    private static void PollInventory()
    {
        int tagSize = Marshal.SizeOf(typeof(TagInfo));
        IntPtr buffer = Marshal.AllocHGlobal(tagSize * 512);
        try
        {
            byte inventoryConfig = 0;
            byte inventoryEnd = 0;
            while (running)
            {
                if (paused)
                {
                    Thread.Sleep(20);
                    continue;
                }
                int count = 0;
                int result = IBAT2000_API_GetInventoryData(deviceId, ref inventoryConfig, buffer, ref count, ref inventoryEnd);
                if (result == 0 && count > 0)
                {
                    count = Math.Min(count, 512);
                    for (int i = 0; i < count; i++)
                    {
                        IntPtr item = IntPtr.Add(buffer, i * tagSize);
                        TagInfo tag = (TagInfo)Marshal.PtrToStructure(item, typeof(TagInfo));
                        string epc = Hex(tag.tagData, tag.dataLength);
                        // The IBAT2000 SDK includes the EPC Protocol Control
                        // word (0x3000) at the start of tagData. It is metadata,
                        // not part of the EPC sent to the application.
                        if (epc.StartsWith("3000", StringComparison.Ordinal))
                            epc = epc.Substring(4);
                        string tid = Hex(tag.tidData, tag.tidLength);
                        if (epc.Length == 0) continue;
                        string lastSeen = DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss", CultureInfo.InvariantCulture);
                        long receivedAt = (long)(DateTime.UtcNow - new DateTime(1970, 1, 1, 0, 0, 0, DateTimeKind.Utc)).TotalMilliseconds;
                        Emit("{\"type\":\"tag\",\"epc\":\"" + epc + "\",\"tid\":\"" + tid + "\",\"rssi\":\"" + tag.wideBandRssi.ToString(CultureInfo.InvariantCulture) + "\",\"antenna\":" + tag.antenna.ToString(CultureInfo.InvariantCulture) + ",\"seen_count\":1,\"received_at\":" + (receivedAt / 1000.0).ToString(CultureInfo.InvariantCulture) + ",\"last_seen\":\"" + lastSeen + "\"}");
                    }
                }
                Thread.Sleep(10);
            }
        }
        finally
        {
            Marshal.FreeHGlobal(buffer);
        }
    }

    public static int Main(string[] args)
    {
        uint baud;
        if (args.Length < 2 || !UInt32.TryParse(args[1], out baud))
        {
            Emit("{\"type\":\"status\",\"connected\":false,\"message\":\"Usage: ibat2000_bridge.exe COM12 115200\"}");
            return 2;
        }
        try
        {
            if (!Connect(args[0], baud)) return 3;
            Thread commandThread = new Thread(ReadCommands);
            commandThread.IsBackground = true;
            commandThread.Start();
            PollInventory();
            IBAT2000_API_EpcStopInventory(deviceId);
            IoT_Ctrl_CloseComDevice((byte)comPortId);
            Emit("{\"type\":\"status\",\"connected\":false,\"message\":\"IBAT2000 disconnected\"}");
            return 0;
        }
        catch (Exception ex)
        {
            Emit("{\"type\":\"status\",\"connected\":false,\"message\":\"IBAT2000 SDK error: " + ex.Message.Replace("\\", "\\\\").Replace("\"", "\\\"") + "\"}");
            try { IoT_Ctrl_CloseComDevice((byte)comPortId); } catch { }
            return 4;
        }
    }
}
