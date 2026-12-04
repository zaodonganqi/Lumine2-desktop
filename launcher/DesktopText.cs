using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Web.Script.Serialization;

internal static class DesktopText
{
    private const string DefaultLocale = "zh-CN";
    private const string English = "en-US";
    private static string locale = DefaultLocale;
    private static readonly Lazy<Dictionary<string, string>> ChineseMessages =
        new Lazy<Dictionary<string, string>>(() => Load(DefaultLocale));
    private static readonly Lazy<Dictionary<string, string>> EnglishMessages =
        new Lazy<Dictionary<string, string>>(() => Load(English));

    internal static string Locale { get { return locale; } }
    internal static string Name { get { return Get("app.name"); } }

    internal static void UseSavedLocale(string data)
    {
        locale = DefaultLocale;
        try
        {
            string settings = File.ReadAllText(Path.Combine(data, "logs", "settings.json"));
            var values = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(settings);
            object value;
            if (values != null && values.TryGetValue("locale", out value) && value as string == English)
                locale = English;
        }
        catch (IOException) { }
        catch (UnauthorizedAccessException) { }
        catch (ArgumentException) { }
        catch (InvalidOperationException) { }
    }

    internal static string Get(string key, params object[] args)
    {
        string format;
        if (locale == English && EnglishMessages.Value.TryGetValue(key, out format))
            return String.Format(CultureInfo.InvariantCulture, format, args);
        return String.Format(CultureInfo.InvariantCulture, ChineseMessages.Value[key], args);
    }

    private static Dictionary<string, string> Load(string language)
    {
        string resource = "Lumine2.Messages." + language + ".json";
        using (var stream = typeof(DesktopText).Assembly.GetManifestResourceStream(resource))
        {
            if (stream == null) throw new InvalidOperationException("Missing desktop message catalog " + language);
            using (var reader = new StreamReader(stream))
                return new JavaScriptSerializer().Deserialize<Dictionary<string, string>>(reader.ReadToEnd());
        }
    }
}
