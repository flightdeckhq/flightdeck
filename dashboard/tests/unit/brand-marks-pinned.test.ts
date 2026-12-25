import { createHash } from "node:crypto";
import { describe, it, expect } from "vitest";
import {
  siApple,
  siDeepseek,
  siDocker,
  siGooglecloud,
  siGooglegemini,
  siKubernetes,
  siLinux,
  siMeta,
  siMistralai,
} from "simple-icons";

// The brand marks the dashboard draws, each by the SHA-256 of its path.
// simple-icons redraws a mark in a minor release when the brand changes
// its logo, and the icon components' own tests compare against the
// package's current path, so they pass whatever it draws. A failure here
// means an update changed a mark users see: look at the new one, decide
// on its shape and its colour together, then change its hash.
const MARKS: [string, { path: string }, string][] = [
  ["Apple", siApple, "1fec640b1cda6f0aa44b59ad34554a3e827a5c1cd494c2d1a2855dad2d7643cb"],
  ["DeepSeek", siDeepseek, "daab1943fd8420ab62e84f14cef45a5b25ade97723aa54ff80f87868e4086561"],
  ["Docker", siDocker, "484488a1e384291d1bd1937b2aee4da83821d2fb283b2b51c737282d95a8ffbf"],
  ["Google Cloud", siGooglecloud, "02705ab00c85f0d299522202c334f7c85852b057f0297b93484a00adb375f56e"],
  ["Google Gemini", siGooglegemini, "a27790dcbe07c23d88893d72097191599ebac4883fba370ea021f952fb75237f"],
  ["Kubernetes", siKubernetes, "703363e94db0e87865654afa59fbf0e73a272aa6e439af3da3fe21aa59b47577"],
  ["Linux", siLinux, "85b7af7a9dfb70d2796772a8e18fe046583a7f24845901e7bf2df489e4f4ef97"],
  ["Meta", siMeta, "f41c434083b43ab12fcdeab3877fa0669e06539f627a20247ead6a0f4a0cd670"],
  ["Mistral AI", siMistralai, "7bee95ec49553dba33f172acec6876c443a37ef65432cf4957aa68022f965b14"],
];

describe("brand marks from simple-icons keep their shapes", () => {
  it.each(MARKS)("%s", (_name, icon, sha256) => {
    expect(createHash("sha256").update(icon.path).digest("hex")).toBe(sha256);
  });
});
