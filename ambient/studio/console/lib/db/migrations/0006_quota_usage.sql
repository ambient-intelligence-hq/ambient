CREATE TABLE "QuotaUsage" (
	"bucket" varchar(32) NOT NULL,
	"count" integer DEFAULT 0 NOT NULL,
	"expiresAt" timestamp NOT NULL,
	"subject" varchar(128) NOT NULL,
	"window" varchar(32) NOT NULL,
	CONSTRAINT "QuotaUsage_subject_bucket_window_pk" PRIMARY KEY("subject","bucket","window")
);
