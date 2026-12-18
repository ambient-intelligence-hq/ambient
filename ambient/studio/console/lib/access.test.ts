// Unit tests for access modes, roles and which index routes need an admin.
// Run: pnpm exec tsx --test lib/access.test.ts
import assert from "node:assert/strict";
import { afterEach, describe, it } from "node:test";
import {
  accessMode,
  engineKeyProblem,
  isGithubLoginAllowed,
  isVisitorPage,
  jobsAllowed,
  pageFallbackFor,
  roleFor,
  safeNextPath,
} from "./access";
import { roleNeeded } from "./ambient/index-access";

const KEYS = [
  "STUDIO_ACCESS",
  "STUDIO_ADMIN_GITHUB_LOGINS",
  "STUDIO_GITHUB_ALLOWLIST",
  "ENGINE_API_KEY",
  "ALLOW_DEFAULT_API_KEY",
  "NODE_ENV",
] as const;
const saved = Object.fromEntries(KEYS.map((k) => [k, process.env[k]]));
const env = process.env as Record<string, string | undefined>;
// Assigning undefined would store the string "undefined" in process.env.
const unset = (key: string) => Reflect.deleteProperty(env, key);

afterEach(() => {
  for (const k of KEYS) {
    if (saved[k] === undefined) {
      unset(k);
    } else {
      env[k] = saved[k];
    }
  }
});

describe("access mode", () => {
  it("is open unless set to closed or github", () => {
    unset("STUDIO_ACCESS");
    assert.equal(accessMode(), "open");
    env.STUDIO_ACCESS = "something";
    assert.equal(accessMode(), "open");
    env.STUDIO_ACCESS = "closed";
    assert.equal(accessMode(), "closed");
    env.STUDIO_ACCESS = "github";
    assert.equal(accessMode(), "github");
  });
});

describe("roles", () => {
  it("open and closed installs have one trust level", () => {
    unset("STUDIO_ACCESS");
    assert.equal(roleFor(undefined), "admin");
    env.STUDIO_ACCESS = "closed";
    assert.equal(roleFor(undefined), "admin");
  });

  it("github installs make only listed logins admins", () => {
    env.STUDIO_ACCESS = "github";
    env.STUDIO_ADMIN_GITHUB_LOGINS = "Alice, bob";
    assert.equal(roleFor("alice"), "admin");
    assert.equal(roleFor("BOB"), "admin");
    assert.equal(roleFor("carol"), "member");
    assert.equal(roleFor(undefined), "member");
    unset("STUDIO_ADMIN_GITHUB_LOGINS");
    assert.equal(roleFor("alice"), "member");
  });
});

describe("jobs", () => {
  it("are for an admin who signed in as one", () => {
    env.STUDIO_ACCESS = "github";
    assert.equal(jobsAllowed("admin"), true);
    assert.equal(jobsAllowed("member"), false);
    assert.equal(pageFallbackFor("/jobs", "admin"), null);
    assert.equal(pageFallbackFor("/jobs", "member"), "/");
    env.STUDIO_ACCESS = "closed";
    assert.equal(jobsAllowed("admin"), true);
  });

  it("are for nobody on an open install, where guests are admins", () => {
    unset("STUDIO_ACCESS");
    assert.equal(jobsAllowed("admin"), false);
    assert.equal(pageFallbackFor("/jobs", "admin"), "/");
    assert.equal(pageFallbackFor("/settings", "admin"), null);
  });
});

describe("github allow-list", () => {
  it("lets anyone in when unset", () => {
    unset("STUDIO_GITHUB_ALLOWLIST");
    assert.equal(isGithubLoginAllowed("anyone"), true);
  });

  it("limits sign-in to listed logins and admins", () => {
    env.STUDIO_GITHUB_ALLOWLIST = "carol";
    env.STUDIO_ADMIN_GITHUB_LOGINS = "alice";
    assert.equal(isGithubLoginAllowed("Carol"), true);
    assert.equal(isGithubLoginAllowed("alice"), true);
    assert.equal(isGithubLoginAllowed("mallory"), false);
  });
});

describe("index routes", () => {
  it("members may read and search", () => {
    assert.equal(roleNeeded("GET", "collections"), "member");
    assert.equal(roleNeeded("GET", "collections/col_1/videos"), "member");
    assert.equal(roleNeeded("GET", "files/f_1/transcript"), "member");
    assert.equal(roleNeeded("POST", "search"), "member");
  });

  it("members may read a collection's table files, and only an admin rebuilds them", () => {
    assert.equal(roleNeeded("GET", "collections/col_1/tables/files"), "member");
    assert.equal(
      roleNeeded("GET", "collections/col_1/tables/files/frames.parquet"),
      "member"
    );
    assert.equal(
      roleNeeded("HEAD", "collections/col_1/tables/files/frames.parquet"),
      "member"
    );
    assert.equal(roleNeeded("POST", "collections/col_1/tables/rebuild"), "admin");
    assert.equal(roleNeeded("POST", "collections/col_1/tables/query"), "admin");
  });

  it("anything that changes the library or spends money needs an admin", () => {
    assert.equal(roleNeeded("POST", "collections"), "admin");
    assert.equal(roleNeeded("PATCH", "collections/col_1"), "admin");
    assert.equal(roleNeeded("POST", "collections/col_1/reindex"), "admin");
    assert.equal(roleNeeded("POST", "imports"), "admin");
    assert.equal(roleNeeded("POST", "imports/estimate"), "admin");
    assert.equal(roleNeeded("POST", "imports/imp_1/cancel"), "admin");
    assert.equal(roleNeeded("GET", "imports"), "admin");
    assert.equal(roleNeeded("DELETE", "collections/col_1"), "admin");
  });
});

describe("engine key", () => {
  it("is only checked in production", () => {
    env.NODE_ENV = "development";
    unset("ENGINE_API_KEY");
    assert.equal(engineKeyProblem(), null);
  });

  it("refuses a missing or default key in production", () => {
    env.NODE_ENV = "production";
    unset("ALLOW_DEFAULT_API_KEY");
    unset("ENGINE_API_KEY");
    assert.match(engineKeyProblem() ?? "", /ENGINE_API_KEY/);
    env.ENGINE_API_KEY = "dev-token";
    assert.match(engineKeyProblem() ?? "", /ENGINE_API_KEY/);
    env.ENGINE_API_KEY = "a-long-random-value";
    assert.equal(engineKeyProblem(), null);
  });

  it("allows the default key when opted in", () => {
    env.NODE_ENV = "production";
    env.ENGINE_API_KEY = "dev-token";
    env.ALLOW_DEFAULT_API_KEY = "1";
    assert.equal(engineKeyProblem(), null);
  });
});

describe("visitor pages", () => {
  it("covers the library, a collection and search only", () => {
    for (const path of [
      "/library",
      "/library/col_1",
      "/library/col_1/opengraph-image",
      "/library/col_1/opengraph-image-10xmby",
      "/search",
      "/r/Ab3_-Ab3_-Ab3_-Ab3_-xy",
    ]) {
      assert.ok(isVisitorPage(path), path);
    }
    for (const path of [
      "/",
      "/library/new",
      "/library/new/opengraph-image",
      "/library/col_1/edit",
      "/settings",
      "/chat/1",
      "/r/short",
      "/r/Ab3_-Ab3_-Ab3_-Ab3_-xy/edit",
      "/r/Ab3_-Ab3_-Ab3_-Ab3_-xy/frame",
    ]) {
      assert.ok(!isVisitorPage(path), path);
    }
  });
});

describe("safeNextPath", () => {
  it("keeps a path on this site", () => {
    assert.equal(
      safeNextPath("/library/col_1?tab=about"),
      "/library/col_1?tab=about"
    );
    assert.equal(safeNextPath("/?collection=col_1"), "/?collection=col_1");
  });

  it("falls back to the home page for anything else", () => {
    for (const next of [
      undefined,
      null,
      "",
      "library",
      "https://evil.example/",
      "//evil.example/",
      "/\\evil.example/",
      `/${"a".repeat(2001)}`,
    ]) {
      assert.equal(safeNextPath(next), "/", String(next).slice(0, 30));
    }
  });
});
