import { compare } from "bcrypt-ts";
import NextAuth, { type DefaultSession } from "next-auth";
import type { DefaultJWT } from "next-auth/jwt";
import Credentials from "next-auth/providers/credentials";
import GitHub from "next-auth/providers/github";
import {
  accessMode,
  isGithubConfigured,
  isGithubLoginAllowed,
  type Role,
  roleFor,
} from "@/lib/access";
import { DUMMY_PASSWORD } from "@/lib/constants";
import { createGuestUser, getUser, upsertGithubUser } from "@/lib/db/queries";
import { authConfig } from "./auth.config";

export type UserType = "guest" | "regular";

declare module "next-auth" {
  interface Session extends DefaultSession {
    user: {
      id: string;
      type: UserType;
      // What the user may do (lib/access.ts). Worked out from the environment on
      // every request, so changing the admin list needs no new sign-in.
      role: Role;
      githubLogin?: string;
    } & DefaultSession["user"];
  }

  interface User {
    email?: string | null;
    id?: string;
    type: UserType;
  }
}

declare module "next-auth/jwt" {
  interface JWT extends DefaultJWT {
    githubLogin?: string;
    id: string;
    type: UserType;
  }
}

// As published at https://github.com/login/oauth/.well-known/openid-configuration
const GITHUB_ISSUER = "https://github.com/login/oauth";

type GithubProfile = {
  id?: number | string;
  login?: string;
  email?: string | null;
  name?: string | null;
  avatar_url?: string | null;
};

export const {
  handlers: { GET, POST },
  auth,
  signIn,
  signOut,
} = NextAuth({
  ...authConfig,
  callbacks: {
    async jwt({ token, user, account, profile }) {
      if (account?.provider === "github" && profile) {
        const gh = profile as GithubProfile;
        const row = await upsertGithubUser({
          email: gh.email,
          githubId: String(gh.id),
          image: gh.avatar_url,
          login: String(gh.login),
          name: gh.name,
        });
        token.id = row.id;
        token.email = row.email;
        token.type = "regular";
        token.githubLogin = String(gh.login);
        return token;
      }
      if (user) {
        token.id = user.id as string;
        token.type = user.type;
      }

      return token;
    },
    session({ session, token }) {
      if (session.user) {
        session.user.id = token.id;
        session.user.type = token.type;
        session.user.githubLogin = token.githubLogin;
        session.user.role = roleFor(token.githubLogin);
      }

      return session;
    },
    signIn({ account, profile }) {
      if (account?.provider !== "github") {
        return true;
      }
      // /api/auth is public, so this runs for anyone who starts the GitHub flow.
      const login = (profile as GithubProfile | undefined)?.login;
      if (accessMode() !== "github" || !login) {
        return false;
      }
      return isGithubLoginAllowed(login);
    },
  },
  providers: [
    // Registered only when its keys are set; refused in signIn() unless
    // STUDIO_ACCESS=github.
    // GitHub's callback carries an `iss` parameter. Without the issuer set here
    // the library compares it with a placeholder and refuses every sign-in.
    ...(isGithubConfigured() ? [GitHub({ issuer: GITHUB_ISSUER })] : []),
    Credentials({
      async authorize(credentials) {
        // GitHub-only installs have no passwords.
        if (accessMode() === "github") {
          return null;
        }
        const email = String(credentials.email ?? "");
        const password = String(credentials.password ?? "");
        const users = await getUser(email);

        if (users.length === 0) {
          await compare(password, DUMMY_PASSWORD);
          return null;
        }

        const [user] = users;

        if (!user.password) {
          await compare(password, DUMMY_PASSWORD);
          return null;
        }

        const passwordsMatch = await compare(password, user.password);

        if (!passwordsMatch) {
          return null;
        }

        return { ...user, type: "regular" };
      },
      credentials: {
        email: { label: "Email", type: "email" },
        password: { label: "Password", type: "password" },
      },
    }),
    Credentials({
      async authorize() {
        // /api/auth is public, so this callback can be called directly.
        if (accessMode() !== "open") {
          return null;
        }
        const [guestUser] = await createGuestUser();
        return { ...guestUser, type: "guest" };
      },
      credentials: {},
      id: "guest",
    }),
  ],
});
