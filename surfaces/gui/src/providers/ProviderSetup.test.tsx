// Auth-method segmented choice + show_when field visibility (Bedrock's "Connect with"):
// only the selected method's fields render, and clicking a segment switches them.
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { ProviderForm, type ProviderSetupState } from "./ProviderSetup";
import type { ProviderInfo } from "../api";

vi.mock("../tauri", () => ({ openExternal: vi.fn() }));

afterEach(cleanup);

const BEDROCK: ProviderInfo = {
  name: "bedrock",
  title: "AWS Bedrock",
  needs_key: true,
  configured: false,
  values: {},
  suggested_models: [],
  recommended_model: null,
  fields: [
    { key: "region", label: "AWS region", secret: false, required: true, help: "", placeholder: "us-east-1" },
    {
      key: "auth_method",
      label: "Connect with",
      secret: false,
      required: false,
      help: "",
      placeholder: "",
      default: "api_key",
      choices: [
        { value: "api_key", label: "Bedrock API key" },
        { value: "profile", label: "AWS profile" },
        { value: "iam", label: "IAM keys" },
      ],
    },
    { key: "bedrock_api_key", label: "Bedrock API key", secret: true, required: false, help: "", placeholder: "ABSK…", show_when: { auth_method: "api_key" } },
    { key: "aws_profile", label: "AWS profile", secret: false, required: false, help: "", placeholder: "default", show_when: { auth_method: "profile" } },
    { key: "aws_secret_access_key", label: "Secret access key", secret: true, required: false, help: "", placeholder: "", show_when: { auth_method: "iam" } },
  ],
};

const CODEX: ProviderInfo = {
  name: "openai-codex",
  title: "ChatGPT / Codex (OAuth)",
  needs_key: false,
  oauth: true,
  configured: false,
  values: {},
  suggested_models: ["chatgpt-4o"],
  recommended_model: "chatgpt-4o",
  fields: [
    {
      key: "base_url",
      label: "Custom endpoint (optional)",
      secret: false,
      required: false,
      help: "",
      placeholder: "https://api.openai.com/v1/responses",
    },
  ],
};

function makePs(
  fields: Record<string, string>,
  setFieldValue = vi.fn(),
  overrides: Partial<ProviderSetupState> = {},
): ProviderSetupState {
  return {
    providers: [BEDROCK],
    ordered: [BEDROCK],
    refreshProviders: async () => {},
    sel: "bedrock",
    info: BEDROCK,
    fields,
    setFieldValue,
    dirty: false,
    verify: { state: "idle" },
    showEndpoint: false,
    setShowEndpoint: () => {},
    keylessOk: new Set(),
    credentialed: false,
    savedState: false,
    secretFilled: true,
    openProvider: () => {},
    backToGallery: () => {},
    runTestAndSave: async () => true,
    removeKey: async () => {},
    cancelBackTimer: () => {},
    statusFor: () => null,
    saveField: async () => {},
    fieldSaved: null,
    codexStatus: null,
    checkingCodexStatus: false,
    handleCodexLogin: async () => {},
    handleCodexLogout: async () => {},
    ...overrides,
  };
}

describe("ProviderForm auth-method choice", () => {
  it("renders only the selected method's fields", () => {
    render(<ProviderForm ps={makePs({ auth_method: "api_key" })} tp="t" />);
    expect(screen.getByTestId("t-field-bedrock_api_key")).toBeTruthy();
    expect(screen.queryByTestId("t-field-aws_profile")).toBeNull();
    expect(screen.queryByTestId("t-field-aws_secret_access_key")).toBeNull();
    expect(screen.getByTestId("t-choice-auth_method-api_key").getAttribute("aria-checked")).toBe("true");
  });

  it("switching the segment swaps the visible fields", () => {
    const setFieldValue = vi.fn();
    const { rerender } = render(
      <ProviderForm ps={makePs({ auth_method: "api_key" }, setFieldValue)} tp="t" />,
    );
    fireEvent.click(screen.getByTestId("t-choice-auth_method-profile"));
    expect(setFieldValue).toHaveBeenCalledWith("auth_method", "profile");
    rerender(<ProviderForm ps={makePs({ auth_method: "profile" }, setFieldValue)} tp="t" />);
    expect(screen.getByTestId("t-field-aws_profile")).toBeTruthy();
    expect(screen.queryByTestId("t-field-bedrock_api_key")).toBeNull();
  });

  it("iam segment shows the key-pair fields", () => {
    render(<ProviderForm ps={makePs({ auth_method: "iam" })} tp="t" />);
    expect(screen.getByTestId("t-field-aws_secret_access_key")).toBeTruthy();
    expect(screen.queryByTestId("t-field-bedrock_api_key")).toBeNull();
  });
});

describe("ProviderForm Codex OAuth contract", () => {
  function codexPs(overrides: Partial<ProviderSetupState> = {}) {
    return makePs({}, vi.fn(), {
      providers: [CODEX],
      ordered: [CODEX],
      sel: "openai-codex",
      info: CODEX,
      codexStatus: null,
      ...overrides,
    });
  }

  it("shows sign-in and never renders an API-key field", () => {
    const login = vi.fn().mockResolvedValue(undefined);
    render(<ProviderForm ps={codexPs({ handleCodexLogin: login })} tp="codex" />);
    expect(screen.getByTestId("codex-codex-signin")).toBeTruthy();
    expect(screen.queryByTestId("codex-field-api_key")).toBeNull();
    fireEvent.click(screen.getByTestId("codex-codex-signin"));
    expect(login).toHaveBeenCalledOnce();
  });

  it("renders the signed-in account and signs out", () => {
    const logout = vi.fn().mockResolvedValue(undefined);
    render(
      <ProviderForm
        ps={codexPs({
          codexStatus: { signed_in: true, status: "signed_in", account: "tester@example.invalid" },
          handleCodexLogout: logout,
        })}
        tp="codex"
      />,
    );
    expect(screen.getByText(/Signed in/)).toBeTruthy();
    expect(screen.getByText(/tester@example.invalid/)).toBeTruthy();
    fireEvent.click(screen.getByTestId("codex-codex-signout"));
    expect(logout).toHaveBeenCalledOnce();
  });

  it.each([
    ["expired", "will refresh on next use"],
    ["refresh_failed", "sign in again"],
  ] as const)("renders recoverable %s status", (status, message) => {
    render(
      <ProviderForm
        ps={codexPs({ codexStatus: { signed_in: true, status, account: "tester@example.invalid" } })}
        tp="codex"
      />,
    );
    expect(screen.getByText(new RegExp(message))).toBeTruthy();
    expect(screen.getByTestId("codex-codex-signout")).toBeTruthy();
  });

  it("keeps the sign-in action disabled while login is pending", () => {
    render(<ProviderForm ps={codexPs({ verify: { state: "testing" } })} tp="codex" />);
    expect(screen.getByTestId("codex-codex-signin")).toHaveProperty("disabled", true);
  });
});
