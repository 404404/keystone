-- Bootstrap the UniFi Protect 7.3+ Find Anything vector database (isSearchHost).
-- Protect rotates the unifi-protect password on adoption via changeUserPassword.
CREATE ROLE "unifi-protect" WITH SUPERUSER LOGIN PASSWORD 'ubnt';
CREATE DATABASE "unifi-protect" OWNER "unifi-protect" ENCODING 'UTF8';

\connect "unifi-protect"
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS intarray;
