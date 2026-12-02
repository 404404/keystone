-- Bootstrap the UniFi Protect 7.3+ Find Anything vector database (isSearchHost).
-- The unifi-protect role is non-superuser and starts with no usable password
-- until Protect adopts Keystone and rotates it via changeUserPassword.
CREATE ROLE "unifi-protect" WITH LOGIN;
CREATE DATABASE "unifi-protect" OWNER "unifi-protect" ENCODING 'UTF8';

\connect "unifi-protect"
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS intarray;
