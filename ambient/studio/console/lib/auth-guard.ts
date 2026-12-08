import { NextResponse } from "next/server";
import { auth } from "@/app/(auth)/auth";
import { accessMode, type Role, visitorsAllowed } from "@/lib/access";
import type { EngineScope } from "@/lib/ambient/engine";

// The signed-in user for an API route, or null. A guest cookie left over from
// before an install stopped allowing guests doesn't count.
export async function currentUser() {
  const session = await auth();
  const user = session?.user;
  if (!user) {
    return null;
  }
  if (accessMode() !== "open" && user.type === "guest") {
    return null;
  }
  return user;
}

// How the engine should answer a call made for this user: members see public
// collections only, admins everything.
export const engineScopeFor = (user: { role: Role }): EngineScope =>
  user.role === "admin" ? undefined : "public";

type Guard =
  | { ok: true; user: NonNullable<Awaited<ReturnType<typeof currentUser>>> }
  | { ok: false; response: NextResponse };

// 401 when signed out, 403 when signed in without the role.
export async function requireRole(role: Role = "member"): Promise<Guard> {
  const user = await currentUser();
  if (!user) {
    return {
      ok: false,
      response: NextResponse.json({ error: "unauthorized" }, { status: 401 }),
    };
  }
  if (role === "admin" && user.role !== "admin") {
    return {
      ok: false,
      response: NextResponse.json(
        { error: "forbidden: admin only" },
        { status: 403 }
      ),
    };
  }
  return { ok: true, user };
}

type Viewer =
  | {
      ok: true;
      scope: EngineScope;
      user: Awaited<ReturnType<typeof currentUser>>;
    }
  | { ok: false; response: NextResponse };

// For routes that only read: a signed-in user, or a visitor when the install
// allows them (STUDIO_PUBLIC_BROWSE). A visitor gets the public scope, like a
// member. 401 otherwise.
export async function requireViewer(): Promise<Viewer> {
  const user = await currentUser();
  if (user) {
    return { ok: true, scope: engineScopeFor(user), user };
  }
  if (visitorsAllowed()) {
    return { ok: true, scope: "public", user: null };
  }
  return {
    ok: false,
    response: NextResponse.json({ error: "unauthorized" }, { status: 401 }),
  };
}
