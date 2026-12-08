ALTER TABLE "User" ADD COLUMN IF NOT EXISTS "githubId" varchar(32);--> statement-breakpoint
ALTER TABLE "User" ADD COLUMN IF NOT EXISTS "githubLogin" varchar(64);--> statement-breakpoint
ALTER TABLE "User" ADD CONSTRAINT "User_githubId_unique" UNIQUE("githubId");
