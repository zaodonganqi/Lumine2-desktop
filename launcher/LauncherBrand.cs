using System.Reflection;

[assembly: AssemblyTitle(LauncherBrand.Name)]
[assembly: AssemblyProduct(LauncherBrand.Name)]
[assembly: AssemblyDescription(LauncherBrand.Name)]

internal static class LauncherBrand
{
    public const string Name = "Lumine2原神一键包";
    public static readonly System.Version Version =
        System.Version.Parse(typeof(LauncherBrand).Assembly.GetName().Version.ToString(3));
}
