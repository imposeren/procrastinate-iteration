-- One database for each test service of compose.yaml, so that they can run at the same time.
-- The postgres image runs this file when it sets up an empty data directory.
CREATE DATABASE tests_py311;
CREATE DATABASE tests_py314;
