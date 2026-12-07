import { contextBridge } from "electron";

const API_BASE_URL_ARGUMENT = "--shafa-api-base-url=";
const API_TOKEN_ARGUMENT = "--shafa-api-token=";

function resolveApiBaseUrl(): string {
  const apiBaseUrlArgument = process.argv.find((argument) =>
    argument.startsWith(API_BASE_URL_ARGUMENT),
  );

  if (apiBaseUrlArgument) {
    const encodedValue = apiBaseUrlArgument.slice(API_BASE_URL_ARGUMENT.length);
    try {
      return decodeURIComponent(encodedValue);
    } catch {
      return encodedValue;
    }
  }

  return process.env.SHAFA_API_BASE_URL ?? "http://127.0.0.1:8000";
}

function resolveApiToken(): string {
  return (
    process.argv.find((argument) => argument.startsWith(API_TOKEN_ARGUMENT))
      ?.slice(API_TOKEN_ARGUMENT.length) ?? ""
  );
}

contextBridge.exposeInMainWorld("desktopShell", {
  apiBaseUrl: resolveApiBaseUrl(),
  apiToken: resolveApiToken(),
  platform: process.platform,
  electronVersion: process.versions.electron,
  chromeVersion: process.versions.chrome,
  cwd: process.cwd(),
});
