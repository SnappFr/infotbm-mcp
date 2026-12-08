# Changelog

All notable changes to this project are documented here.
The format follows [Conventional Commits](https://www.conventionalcommits.org/)
and the versions follow [Semantic Versioning](https://semver.org/).

## [0.4.0](https://github.com/SnappFr/infotbm-mcp/compare/v0.3.0...v0.4.0) - 2026-12-08

### Features

- **tools**: Add find_place to locate addresses and landmarks ([4831d95](https://github.com/SnappFr/infotbm-mcp/commit/4831d95d941001fb6343eae3ee7f73066eb75027))

### Bug fixes

- **stops**: Apply the nearby limit after dropping unserved stops ([b4b996a](https://github.com/SnappFr/infotbm-mcp/commit/b4b996a13fef127bdf151bf566a019d1fa9277c4))

### Performance

- **stops**: Look up serving lines without scanning stop_times ([9a69771](https://github.com/SnappFr/infotbm-mcp/commit/9a69771937377ac2c1b452e31a15de5323d7d79d))

### Documentation

- **changelog**: V0.3.0 ([ca334d4](https://github.com/SnappFr/infotbm-mcp/commit/ca334d4643498498465e3c170220e0162ea4a72f))
- Update clone URL and GHCR image path after the move to SnappFr ([95f1c64](https://github.com/SnappFr/infotbm-mcp/commit/95f1c64fa066b2c6ef1ead4c1bcf6ee5443c7b87))

### Build and CI

- Point repository URLs at the SnappFr organization ([5b415bf](https://github.com/SnappFr/infotbm-mcp/commit/5b415bf0d7e4c7a9a1f6357a48da11e603cfd693))

### Dependencies

- **deps**: Bump dnspython from 2.8.0 to 2.9.2 ([d9f8435](https://github.com/SnappFr/infotbm-mcp/commit/d9f8435620f6059748564880bc5634723139ce74))
- **deps**: Bump the github-actions group across 1 directory with 9 updates ([84e8b89](https://github.com/SnappFr/infotbm-mcp/commit/84e8b890873558afb213e2ccd824ce8871e18c89))
- **deps**: Bump the python-dependencies group across 1 directory with 8 updates ([014f645](https://github.com/SnappFr/infotbm-mcp/commit/014f645a897f896cbf6f581637760f9720b3dbb0))
- **deps**: Bump pyjwt from 2.13.0 to 2.15.0 ([6ae0561](https://github.com/SnappFr/infotbm-mcp/commit/6ae05614b155604140ba1171da7ea038a234fede))
## [0.3.0](https://github.com/SnappFr/infotbm-mcp/compare/v0.2.0...v0.3.0) - 2026-11-05

### Features

- **find_stop**: Show which lines serve each stop result ([307fd03](https://github.com/SnappFr/infotbm-mcp/commit/307fd038047d417b37d1d2c6318a40c412b08dad))
- **server**: Add an HTTP transport option for shared deployments ([e16fd6a](https://github.com/SnappFr/infotbm-mcp/commit/e16fd6ac0b8b152d5f593745c121b6256bc3f8ba))
- **server**: Annotate every tool as read-only ([efba178](https://github.com/SnappFr/infotbm-mcp/commit/efba1783f27c66a4c1d90a81d5be7a26f783d0ff))
- **server**: Add plan_trip, direct and one-transfer journeys from the timetable ([2677c55](https://github.com/SnappFr/infotbm-mcp/commit/2677c55dbbafdf736447f9c1eb4ccfa54771d29a))
- **alerts**: Filter service_alerts by stop and surface them on next_departures ([8cfac75](https://github.com/SnappFr/infotbm-mcp/commit/8cfac754266c9b17e36b09dbf3c69ef7aacad3d0))
- **sources**: Add bike_stations and park_and_ride tools ([185bb8f](https://github.com/SnappFr/infotbm-mcp/commit/185bb8fa728fbbd34f1c9ad02a9f3a7b7ea883b8))
- **server**: Add optional bearer auth and a /health endpoint to HTTP transport ([38d20d8](https://github.com/SnappFr/infotbm-mcp/commit/38d20d84de7f4f9de20a43591a19e0b84c781ae1))
- **plan_trip**: Roll over to the next service day once nothing is left ([e2ce3c4](https://github.com/SnappFr/infotbm-mcp/commit/e2ce3c4033ebb7c4cc30e4ded585e2ed6ab0083b))
- **runtime**: Retain warm data and back off failed refreshes ([e71f452](https://github.com/SnappFr/infotbm-mcp/commit/e71f4522d0f47087b2bf2459faa19f581a6ccab4))
- **sources**: Report freshness and sanitize upstream failures ([ab7c16f](https://github.com/SnappFr/infotbm-mcp/commit/ab7c16f83ab47f882dbbf8d90b534f3f0dcd3203))
- **planner**: Support arrival deadlines and bounded transfers ([6a76d61](https://github.com/SnappFr/infotbm-mcp/commit/6a76d61d3c1111c51396c7983f637d5f68ecc667))
- **mcp**: Expose structured results and operational controls ([3ac72ec](https://github.com/SnappFr/infotbm-mcp/commit/3ac72ec169b5ae60bdf8970cbf03ebaf79f8b546))
- Improve feed reliability and extend journey planning ([498a6c9](https://github.com/SnappFr/infotbm-mcp/commit/498a6c9beb412cf4bff776ccf378f8c6cab69497))
- **bm-opendata**: Use VCub mdate as bike feed observation time ([da9d69d](https://github.com/SnappFr/infotbm-mcp/commit/da9d69da146556f9ea0b5faaa0bbe91ff2300248))

### Bug fixes

- **ci**: Stop git-cliff from calling the GitHub API ([cb53f42](https://github.com/SnappFr/infotbm-mcp/commit/cb53f429f7a1708a26b695fca5c64a9376b6176d))
- **server**: Answer "no line matches" for an unknown or lowercase line ([595d7c0](https://github.com/SnappFr/infotbm-mcp/commit/595d7c028b74c417ddd7758991045384ba1dac93))
- **resolve**: Match stop names accent- and case-insensitively ([922c608](https://github.com/SnappFr/infotbm-mcp/commit/922c6088dc0923cc97c62081040e7873b820e76f))
- **timetable**: Default to the running service day before 04:00 ([25f43c7](https://github.com/SnappFr/infotbm-mcp/commit/25f43c74390c6ab8cb9179f8b62f7cd4099a6ce5))
- **server**: Make the next_departures fallback show what is still to come ([24f0931](https://github.com/SnappFr/infotbm-mcp/commit/24f0931c7c037a87799bc1842928ed675882dc15))
- **saeiv**: Stop caching a failed SV_LIGNE_A fetch for an hour ([cf1da89](https://github.com/SnappFr/infotbm-mcp/commit/cf1da89d3fbb60b8f3a871737ea2efa1af6cc230))
- **server**: Compare fallback departures in UTC across DST changes ([a14e994](https://github.com/SnappFr/infotbm-mcp/commit/a14e994955a3452048fbf38d33cf6a1bec31a927))
- **server**: Claim a trip's delay even when its run is filtered out ([113b1a3](https://github.com/SnappFr/infotbm-mcp/commit/113b1a354d59b886b3292451df2a61977fc64b6c))
- **gtfs_static**: Resolve the line filter before the service calendar ([8deb1d1](https://github.com/SnappFr/infotbm-mcp/commit/8deb1d12546f6153ebb432649c2265119076d352))
- **server**: Tighten the freshness throttle for multi-instance setups ([6fa73dd](https://github.com/SnappFr/infotbm-mcp/commit/6fa73dddc87e50e7fec0d9cdbfc44b19f4fca6a9))
- **cache**: Rebind the shared HTTP client without leaking one ([d055b63](https://github.com/SnappFr/infotbm-mcp/commit/d055b632eab81cee911ce3bd1daf7b16f93bd083))
- **gtfs**: Publish complete datasets in one transaction ([d16c92f](https://github.com/SnappFr/infotbm-mcp/commit/d16c92f6280946ec00147d6d55340d486f90a5aa))
- **docker**: Follow the configured health port and bound HTTP traffic ([792a8d2](https://github.com/SnappFr/infotbm-mcp/commit/792a8d2f1559a4d1a0a072aaf8230ff22e97d1e4))
- **docker**: Protect runtime dependencies and trim build inputs ([4f601f1](https://github.com/SnappFr/infotbm-mcp/commit/4f601f12b3db30bace7da280bc0efdb270d186cc))
- **compose**: Restrict filesystem access and container privileges ([a5e4d35](https://github.com/SnappFr/infotbm-mcp/commit/a5e4d357fa42b3349c46f2b6425de95bd57c9839))
- **docker**: Ship PostgreSQL and MySQL drivers in the image ([8d73618](https://github.com/SnappFr/infotbm-mcp/commit/8d7361843824dc801af7ad3ea074a58c7ae9c637))

### Performance

- **sources**: Share one httpx.AsyncClient per process instead of per request ([0eccf03](https://github.com/SnappFr/infotbm-mcp/commit/0eccf03ac6c846a07987fc15c196ca0a8f81fc88))
- **saeiv**: Use the shared HTTP client and avoid the per-pair regex cost ([7a5cfbc](https://github.com/SnappFr/infotbm-mcp/commit/7a5cfbc9370ea09f1f5c7d6c96687174fc5ce4a5))
- **server**: Check GTFS freshness at most once per interval ([2f8ddde](https://github.com/SnappFr/infotbm-mcp/commit/2f8ddde62f6e08f4ff5f6aacd49c426f67a82b84))
- **timetable**: Query a whole stop group once instead of per platform ([7b1f003](https://github.com/SnappFr/infotbm-mcp/commit/7b1f0033eb065a3a5132ff62dbe3cf0e548efe35))

### Refactoring

- **sources**: Fix saeiv's logger name and siri's stop-monitoring cache key ([eb4f53e](https://github.com/SnappFr/infotbm-mcp/commit/eb4f53e5a91d47af27cfd40f5a1351701d375cab))

### Documentation

- Bring CLAUDE.md in line with the throttled cache, PyPI publishing and fallback board ([1fe0ebf](https://github.com/SnappFr/infotbm-mcp/commit/1fe0ebf2b57f21c0380160546daea9159911d5fd))
- Document uvx install, HTTP transport, GTFS check interval and the fallback board ([b065621](https://github.com/SnappFr/infotbm-mcp/commit/b06562134e9cbee572d133746ce4468f746bf0ef))
- Cover HTTP auth, /health and the Docker deployment ([6d7149f](https://github.com/SnappFr/infotbm-mcp/commit/6d7149f3e5609c692a5e808bbf4f7e5001030cc5))
- Add public launch readiness assessment ([1f3fc16](https://github.com/SnappFr/infotbm-mcp/commit/1f3fc1643fc53f8c775c15236a0f13593f951e1b))
- Require French for all project documentation ([9715e1a](https://github.com/SnappFr/infotbm-mcp/commit/9715e1ad65a2c7411fdfa30e1e4a1efa6b80a9ea))
- Translate public launch readiness assessment to French ([80ddea6](https://github.com/SnappFr/infotbm-mcp/commit/80ddea6eb43b926b04116031dfd3b270dcf0d1b5))
- Describe reliability guarantees and journey limits ([1de3d6c](https://github.com/SnappFr/infotbm-mcp/commit/1de3d6c0b0bcef3d615c2bbedabaa0831813ccf1))
- Add Codex guidance referencing CLAUDE.md ([e2297ab](https://github.com/SnappFr/infotbm-mcp/commit/e2297ab9dd89ed398e72dff6a51c6794b4fd9b24))
- Add Codex guidance referencing CLAUDE.md (#11) ([3133e02](https://github.com/SnappFr/infotbm-mcp/commit/3133e02157351751f1e45d12eb3d87d500ee4785))
- Consolidate project instructions in AGENTS.md ([5bea207](https://github.com/SnappFr/infotbm-mcp/commit/5bea207b4df35677a971af32d6213705ce7de2c6))
- Record live XtraData check of bike and park layers ([e36397a](https://github.com/SnappFr/infotbm-mcp/commit/e36397a38703aefce2e17185c4a815438e992168))

### Build and CI

- Add PyPI project URLs and trove classifiers ([5a2d9de](https://github.com/SnappFr/infotbm-mcp/commit/5a2d9de28d25ff113307dedcb4ec8295a7305b9d))
- Publish to PyPI on release via trusted publishing ([81a6ea9](https://github.com/SnappFr/infotbm-mcp/commit/81a6ea9dee21dd4d3c4b4e7820ac2f373f5e0799))
- Add dependabot for github-actions and uv, grouped weekly ([b751af2](https://github.com/SnappFr/infotbm-mcp/commit/b751af27c05d305bf326b2f9e022260dc698c802))
- Accept pre-release tags and make the PyPI step re-runnable ([9a02468](https://github.com/SnappFr/infotbm-mcp/commit/9a02468b83f81c77a4295124d982682202a16cdf))
- Ignore the .claude/ directory ([341afda](https://github.com/SnappFr/infotbm-mcp/commit/341afdadf1ec48c4d5bf1bee0ccfb32e18ba3b1d))
- Add a Docker image and compose example for the HTTP transport ([4afce6a](https://github.com/SnappFr/infotbm-mcp/commit/4afce6a1efe3c0f8afb130f4b1cb21c0399a22d2))
- Drop the PyPI publish jobs from the release workflow ([b6443bc](https://github.com/SnappFr/infotbm-mcp/commit/b6443bc3118e7227f28831828c6fea0fa81060e1))
- Add a Dockerfile for the HTTP transport ([c68876c](https://github.com/SnappFr/infotbm-mcp/commit/c68876cffb4bed67408c4d0915d663971e1c0a16))
- Build and push the Docker image to GHCR and Docker Hub ([393e935](https://github.com/SnappFr/infotbm-mcp/commit/393e9357e65f02c3927bfeaf4e8ada2cc8527176))
- **docker**: Require the delete scope for the Docker Hub description upload ([f1b0c0c](https://github.com/SnappFr/infotbm-mcp/commit/f1b0c0c32eb558f224609e2dd7b548b418434cce))
- **db**: Require import and concurrency checks on both backends ([4367051](https://github.com/SnappFr/infotbm-mcp/commit/4367051ed800caa1a0726bed2f33c4d5c2601f45))
- **docker**: Publish provenance and SBOM attestations ([a42bce6](https://github.com/SnappFr/infotbm-mcp/commit/a42bce6c5a6a25924f481eb7a3d94fab486138ee))

### Dependencies

- **deps**: Bump the python-dependencies group with 5 updates ([7e70e65](https://github.com/SnappFr/infotbm-mcp/commit/7e70e6541329525ffcfa782a56e994dd11a18feb))
## [0.2.0](https://github.com/SnappFr/infotbm-mcp/releases/tag/v0.2.0) - 2026-09-18

### Features

- Scaffold infotbm MCP server with config, models and text formatting ([513868b](https://github.com/SnappFr/infotbm-mcp/commit/513868b9759eee6779e5de1c140d34dac4caa297))
- **db**: Add GTFS cache portable across SQLite, PostgreSQL and MySQL ([d7a15f3](https://github.com/SnappFr/infotbm-mcp/commit/d7a15f32f1a919956bd3638deb5e1ebe25d308bc))
- **sources**: Add SIRI-Lite and GTFS-RT clients with TTL caching ([aa057ef](https://github.com/SnappFr/infotbm-mcp/commit/aa057efcfb4ac0924b6e0600c751c61a2159fcf6))
- **sources**: Add optional SAEIV enrichment and database test containers ([40b12bb](https://github.com/SnappFr/infotbm-mcp/commit/40b12bb25a888fcdc495d177a5eeb2b64ec5dfee))
- **server**: Expose eight MCP tools over platform-group stop resolution ([e27be57](https://github.com/SnappFr/infotbm-mcp/commit/e27be5743cd11d79ec485d63968db52429771d1d))
- **prompts**: Expose five task prompts wrapping the tools ([9a4c6e9](https://github.com/SnappFr/infotbm-mcp/commit/9a4c6e985f7e3f8d61e00d0072b79bd718ad712c))

### Bug fixes

- **db**: Detach deferred indexes so repeated engines can build the schema ([07a2a53](https://github.com/SnappFr/infotbm-mcp/commit/07a2a5379ce6ccf98d6d23e034ff034bc7120f6a))
- **db**: Seed feed_meta in import_gtfs so feed version is never silently lost ([6f291ab](https://github.com/SnappFr/infotbm-mcp/commit/6f291ab8a371be99d6604ef9c0089795ec8f2f06))

### Documentation

- Write project README with tools, data sources and known limits ([a92ea34](https://github.com/SnappFr/infotbm-mcp/commit/a92ea34b40498118ba91455b9fc2b35c8c7170e5))
- Document the prompt templates ([b7560ae](https://github.com/SnappFr/infotbm-mcp/commit/b7560ae3aca2a873ec0167e7266f622b0ae63673))
- Add CLAUDE.md covering the architecture invariants ([feae7a1](https://github.com/SnappFr/infotbm-mcp/commit/feae7a108510dad06348901ba3dd51b01375d4b6))
- Cover the prompt module in CLAUDE.md ([85fd945](https://github.com/SnappFr/infotbm-mcp/commit/85fd9452fed9908a37cb325dbe9196a3d23a37d1))
- Switch the README to French and verify every command ([5c787e4](https://github.com/SnappFr/infotbm-mcp/commit/5c787e4c5b98a5d70a26d87b9e0874ac3f007b99))
- Record the French README rule and drop the em dashes ([e938a9c](https://github.com/SnappFr/infotbm-mcp/commit/e938a9c58723dfba852e7a1d19c9c8604bcd7d4f))
- Replace the manual version bump rule with the tag-driven flow ([5f55031](https://github.com/SnappFr/infotbm-mcp/commit/5f55031fd230f5db67ef45acbf80fbc263fdbeed))

### Tests

- Cover text formatting, including GTFS times past midnight ([c1c82a6](https://github.com/SnappFr/infotbm-mcp/commit/c1c82a65f9c930660d1c144b322e24abc1679be6))
- Add offline suite over a synthetic GTFS fixture and three backends ([81920c7](https://github.com/SnappFr/infotbm-mcp/commit/81920c759fafcaea27d3c9b79272d98a58de150a))
- Cover the GTFS loader, its build lock and the SAEIV enrichment ([ff24083](https://github.com/SnappFr/infotbm-mcp/commit/ff24083aa70a02cf0910a256586a18da2becde65))
- Drop the index workaround made obsolete by the schema fix ([4ecdcca](https://github.com/SnappFr/infotbm-mcp/commit/4ecdccae1d7f0e87ab4258baf98d6ac137d1ea3d))
- Pin the two version declarations to each other ([91e3da9](https://github.com/SnappFr/infotbm-mcp/commit/91e3da9eeaf389493bd2c36a91a0eda3f2dbaeeb))

### Build and CI

- Derive the version from the git tag with hatch-vcs ([4e4f5c4](https://github.com/SnappFr/infotbm-mcp/commit/4e4f5c4c92bbf60beb4b65d56737f904b2a6842a))
- Lint and test on push and pull requests ([7b4fab0](https://github.com/SnappFr/infotbm-mcp/commit/7b4fab0a8ce335f05109d61bc2c087c7d1f520ba))
- Generate the changelog and publish a release on tag ([98dae55](https://github.com/SnappFr/infotbm-mcp/commit/98dae55f20f163a6c69c3ea31d920b5e43ae15be))

