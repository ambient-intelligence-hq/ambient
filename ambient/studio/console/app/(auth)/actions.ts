"use server";

import { z } from "zod";

import { accessMode, safeNextPath } from "@/lib/access";
import { isClosedAccess } from "@/lib/constants";
import { createUser, getUser } from "@/lib/db/queries";

import { signIn } from "./auth";

const authFormSchema = z.object({
  email: z.email(),
  password: z.string().min(6),
});

export type LoginActionState = {
  status: "idle" | "in_progress" | "success" | "failed" | "invalid_data";
};

export const login = async (
  _: LoginActionState,
  formData: FormData
): Promise<LoginActionState> => {
  try {
    const validatedData = authFormSchema.parse({
      email: formData.get("email"),
      password: formData.get("password"),
    });

    await signIn("credentials", {
      email: validatedData.email,
      password: validatedData.password,
      redirect: false,
    });

    return { status: "success" };
  } catch (error) {
    if (error instanceof z.ZodError) {
      return { status: "invalid_data" };
    }

    return { status: "failed" };
  }
};

export type RegisterActionState = {
  status:
    | "idle"
    | "in_progress"
    | "success"
    | "failed"
    | "user_exists"
    | "invalid_data";
};

export const register = async (
  _: RegisterActionState,
  formData: FormData
): Promise<RegisterActionState> => {
  // Server actions can be invoked from any page, so hiding /register isn't enough.
  if (isClosedAccess()) {
    return { status: "failed" };
  }

  try {
    const validatedData = authFormSchema.parse({
      email: formData.get("email"),
      password: formData.get("password"),
    });

    const [user] = await getUser(validatedData.email);

    if (user) {
      return { status: "user_exists" } as RegisterActionState;
    }
    await createUser(validatedData.email, validatedData.password);
    await signIn("credentials", {
      email: validatedData.email,
      password: validatedData.password,
      redirect: false,
    });

    return { status: "success" };
  } catch (error) {
    if (error instanceof z.ZodError) {
      return { status: "invalid_data" };
    }

    return { status: "failed" };
  }
};

// GitHub-only installs: start the OAuth flow. Who may finish it is decided in
// the signIn callback (app/(auth)/auth.ts).
// `next` is the page the visitor was on or asked for; they land back there.
export const signInWithGithub = async (formData: FormData) => {
  if (accessMode() !== "github") {
    return;
  }
  const base = process.env.NEXT_PUBLIC_BASE_PATH ?? "";
  const next = safeNextPath(formData.get("next"));
  await signIn("github", { redirectTo: `${base}${next}` });
};
