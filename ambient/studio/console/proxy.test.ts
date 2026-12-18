// Unit tests for who the proxy lets through in open and closed access.
// Run: pnpm exec tsx --test proxy.test.ts
import assert from "node:assert/strict";
import { afterEach, describe, it } from "node:test";
import { NextRequest } from "next/server";
import { encode } from "next-auth/jwt";
import { config, proxy } from "./proxy";

process.env.AUTH_SECRET = "test-secret-for-proxy-tests";

const COOKIE = "authjs.session-token";

async function request(
  path: string,
  email?: string,
  githubLogin?: string,
  method = "GET"
) {
  const headers = new Headers();
  if (email) {
    const token = await encode({
      salt: COOKIE,
      secret: process.env.AUTH_SECRET as string,
      token: { email, githubLogin, id: "user-id", type: "regular" },
    });
    headers.set("cookie", `${COOKIE}=${token}`);
  }
  return new NextRequest(`http://localhost:3000${path}`, { headers, method });
}

// A pass-through response carries this header instead of a redirect or a body.
const passedThrough = (res: Response) =>
  res.headers.get("x-middleware-next") === "1";

afterEach(() => {
  delete process.env.STUDIO_ACCESS;
  delete process.env.STUDIO_ADMIN_GITHUB_LOGINS;
  delete process.env.STUDIO_PUBLIC_BROWSE;
});

describe("closed access", () => {
  const close = () => {
    process.env.STUDIO_ACCESS = "closed";
  };

  it("sends signed-out pages to /login", async () => {
    close();
    const res = await proxy(await request("/"));
    assert.equal(res.status, 307);
    assert.equal(new URL(res.headers.get("location") ?? "").pathname, "/login");
  });

  it("shows /login but not /register when signed out", async () => {
    close();
    assert.ok(passedThrough(await proxy(await request("/login"))));
    const res = await proxy(await request("/register"));
    assert.equal(new URL(res.headers.get("location") ?? "").pathname, "/login");
  });

  it("rejects signed-out API calls with 401", async () => {
    close();
    const res = await proxy(await request("/api/ambient/files/abc/content"));
    assert.equal(res.status, 401);
  });

  it("treats an old guest cookie as signed out", async () => {
    close();
    const page = await proxy(await request("/", "guest-123"));
    assert.equal(
      new URL(page.headers.get("location") ?? "").pathname,
      "/login"
    );
    const api = await proxy(await request("/api/history", "guest-123"));
    assert.equal(api.status, 401);
  });

  it("lets a signed-in user through", async () => {
    close();
    const res = await proxy(await request("/", "admin@example.com"));
    assert.ok(passedThrough(res));
  });

  it("lets the one account into jobs", async () => {
    close();
    const res = await proxy(await request("/jobs", "admin@example.com"));
    assert.ok(passedThrough(res));
  });

  it("keeps the health check public", async () => {
    close();
    assert.equal((await proxy(await request("/ping"))).status, 200);
  });
});

describe("github access", () => {
  const github = () => {
    process.env.STUDIO_ACCESS = "github";
    process.env.STUDIO_ADMIN_GITHUB_LOGINS = "alice";
  };
  const target = (res: Response) =>
    new URL(res.headers.get("location") ?? "").pathname;

  it("sends members away from admin-only pages", async () => {
    github();
    const settings = await proxy(await request("/settings", "b@x.io", "bob"));
    assert.equal(target(settings), "/");
    const create = await proxy(await request("/library/new", "b@x.io", "bob"));
    assert.equal(target(create), "/library");
    const jobs = await proxy(await request("/jobs", "b@x.io", "bob"));
    assert.equal(target(jobs), "/");
    const run = await proxy(
      await request("/jobs?run=run_abc", "b@x.io", "bob")
    );
    assert.equal(target(run), "/");
  });

  it("lets members into the rest", async () => {
    github();
    const res = await proxy(await request("/library", "b@x.io", "bob"));
    assert.ok(passedThrough(res));
  });

  it("lets admins into admin-only pages", async () => {
    github();
    const res = await proxy(await request("/settings", "a@x.io", "alice"));
    assert.ok(passedThrough(res));
    const jobs = await proxy(
      await request("/jobs?run=run_1", "a@x.io", "alice")
    );
    assert.ok(passedThrough(jobs));
  });
});

describe("visitors", () => {
  const open = () => {
    process.env.STUDIO_ACCESS = "github";
    process.env.STUDIO_PUBLIC_BROWSE = "1";
  };
  const location = (res: Response) => {
    const url = new URL(res.headers.get("location") ?? "");
    return `${url.pathname}${url.search}`;
  };
  const visit = async (path: string, method = "GET") =>
    proxy(await request(path, undefined, undefined, method));

  it("lets a visitor open the library, a collection and search", async () => {
    open();
    for (const path of [
      "/library",
      "/library/col_1?tab=about",
      "/search?q=x",
    ]) {
      assert.ok(passedThrough(await visit(path)), path);
    }
  });

  it("lets a visitor make the read-only calls those pages make", async () => {
    open();
    for (const [method, path] of [
      ["GET", "/api/ambient/index/collections"],
      ["GET", "/api/ambient/index/collections/col_1/videos"],
      ["POST", "/api/ambient/index/search"],
      ["GET", "/api/ambient/files/vid_1/content"],
      ["GET", "/api/ambient/files/vid_1/thumbnail"],
    ]) {
      assert.ok(passedThrough(await visit(path, method)), `${method} ${path}`);
    }
  });

  it("lets anyone read the legal pages", async () => {
    open();
    for (const path of ["/terms", "/privacy", "/attributions"]) {
      assert.ok(passedThrough(await visit(path, "GET")), path);
    }
  });

  it("refuses a visitor everything else", async () => {
    open();
    for (const [method, path] of [
      ["POST", "/api/ambient/index/collections"],
      ["PATCH", "/api/ambient/index/collections/col_1"],
      ["GET", "/api/ambient/index/imports"],
      ["POST", "/api/ambient/files/import"],
      ["POST", "/api/ambient/files/vid_1/content"],
      ["POST", "/api/ambient/files/vid_1/thumbnail"],
      ["POST", "/api/chat"],
      ["GET", "/api/history"],
    ]) {
      assert.equal(
        (await visit(path, method)).status,
        401,
        `${method} ${path}`
      );
    }
  });

  it("sends a visitor to sign in, and back to what they asked for", async () => {
    open();
    assert.equal(
      location(await visit("/?collection=col_1")),
      `/login?next=${encodeURIComponent("/?collection=col_1")}`
    );
    assert.equal(
      location(await visit("/library/new")),
      `/login?next=${encodeURIComponent("/library/new")}`
    );
    assert.equal(
      location(await visit("/settings")),
      `/login?next=${encodeURIComponent("/settings")}`
    );
  });

  it("shows a visitor the library instead of the chat home", async () => {
    open();
    assert.equal(location(await visit("/")), "/library");
  });

  it("is off unless STUDIO_PUBLIC_BROWSE is set, and only on GitHub installs", async () => {
    process.env.STUDIO_ACCESS = "github";
    assert.equal(
      location(await visit("/library")),
      `/login?next=${encodeURIComponent("/library")}`
    );
    assert.equal((await visit("/api/ambient/index/collections")).status, 401);
    process.env.STUDIO_ACCESS = "closed";
    process.env.STUDIO_PUBLIC_BROWSE = "1";
    assert.equal(location(await visit("/library")), "/login");
  });
});

describe("open access", () => {
  it("still gives signed-out visitors a guest session", async () => {
    const res = await proxy(await request("/chat/abc"));
    const location = new URL(res.headers.get("location") ?? "");
    assert.equal(location.pathname, "/api/auth/guest");
  });

  it("lets guests through", async () => {
    assert.ok(passedThrough(await proxy(await request("/", "guest-123"))));
  });

  // Everyone is an admin on an open install, guests included: jobs spend on
  // the server's key, so nobody gets them there.
  it("keeps everyone out of jobs", async () => {
    const sent = await Promise.all(
      ["guest-123", "someone@example.com"].map(async (who) =>
        proxy(await request("/jobs", who))
      )
    );
    for (const res of sent) {
      assert.equal(new URL(res.headers.get("location") ?? "").pathname, "/");
    }
  });
});

describe("matcher", () => {
  const gated = (path: string) =>
    config.matcher.some((pattern) => new RegExp(`^${pattern}$`).test(path));

  it("leaves the assets the login page shows signed out public", () => {
    assert.equal(gated("/icon.png"), false);
    assert.equal(gated("/ambient-mark.jpg"), false);
  });

  it("still gates pages and API routes", () => {
    assert.equal(gated("/"), true);
    assert.equal(gated("/settings"), true);
    assert.equal(gated("/api/history"), true);
  });
});
