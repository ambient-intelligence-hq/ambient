"use client";

import { useSession } from "next-auth/react";

// Whether the signed-in user may manage the library (collections, imports,
// uploads, agent definitions). False while the session is loading, so admin
// controls never flash for a member. The server checks again on every call;
// this only decides what to show.
export function useIsAdmin(): boolean {
  const { data } = useSession();
  return data?.user?.role === "admin";
}
