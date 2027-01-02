# Changelog

Rendered by CI and committed back at the end of a release -- do not edit by
hand. Release notes also appear on the GitHub Releases page, one per tag.

## [2.32.68](https://github.com/hyperi-io/scalo-py/compare/v2.32.67...v2.32.68) (2027-01-02)

### Bug Fixes

* **config:** drop malformed or unreadable tables on branch switch ([5abcd9d](https://github.com/hyperi-io/scalo-py/commit/5abcd9dbfce9570ebc6506d34637c19d12044077))
* **config:** report invalid YAML tag values ([287c0d9](https://github.com/hyperi-io/scalo-py/commit/287c0d90a21cadd5fb77cb687de53320027d4cbb))
* **deps:** vendor scalo-rs v2.15.7 ([d2bb405](https://github.com/hyperi-io/scalo-py/commit/d2bb4050ae716d6d45ce2c491cbf206437450bab))
* **kafka:** count records queued as a flush ends ([28bdc1d](https://github.com/hyperi-io/scalo-py/commit/28bdc1def6afc2d3cf6271169a862b46056be2cd))
* **kafka:** raise a fatal error that Python drops ([98b6d4d](https://github.com/hyperi-io/scalo-py/commit/98b6d4d5bdf92007a5b3fa06a549e97533de4941))
* **kafka:** replace producer after a fatal error ([bc64a0e](https://github.com/hyperi-io/scalo-py/commit/bc64a0e39833cb24d93007426dde90e0b3e8c93b))
* **kafka:** run the callbacks a producer leaves on exit ([d4217b7](https://github.com/hyperi-io/scalo-py/commit/d4217b7553f7a4c0cdf5034e5e84877c8194cf72))

## [2.32.67](https://github.com/hyperi-io/scalo-py/compare/v2.32.66...v2.32.67) (2027-01-02)

### Bug Fixes

* **secrets:** drop a secret a batch read finds gone ([715329c](https://github.com/hyperi-io/scalo-py/commit/715329c2cd36e3e1e6f8195baa18bea7afbe5f7b)), closes [#436](https://github.com/hyperi-io/scalo-py/issues/436)

## [2.32.66](https://github.com/hyperi-io/scalo-py/compare/v2.32.65...v2.32.66) (2027-01-02)

### Bug Fixes

* **config:** merge nested YAML blocks correctly ([0b919d2](https://github.com/hyperi-io/scalo-py/commit/0b919d26edd793c769c18184085a68057cba388d))
* **config:** read scalo's quoted settings as numbers and flags ([68053bc](https://github.com/hyperi-io/scalo-py/commit/68053bcdccf0b3813e32708d3f801b56c31f57c2))
* **deps:** copy shared files from scalo-rs v2.15.4 ([4284340](https://github.com/hyperi-io/scalo-py/commit/4284340dfa8855a3fea4cbe74200004f601a9420))
* **deps:** require mcp 2.4.1 ([1765702](https://github.com/hyperi-io/scalo-py/commit/1765702616b4d515b37adbc0e8bf303307bef1a6))
* **deps:** update the locked packages ([53ea880](https://github.com/hyperi-io/scalo-py/commit/53ea880406eec96ccdc77c91c92308deb076785b))
* **deps:** vendor scalo-rs v2.15.5 ([39a3de3](https://github.com/hyperi-io/scalo-py/commit/39a3de34915613b4ace1ce74d714469911f52587))
* **deps:** vendor scalo-rs v2.15.6 ([61e0f53](https://github.com/hyperi-io/scalo-py/commit/61e0f530cbf35ce136faf46ad45249f995b30506))
* **metrics:** shut a span exporter down once ([c06909d](https://github.com/hyperi-io/scalo-py/commit/c06909d01d5cf9b7c3b61387871e092ed382397c)), closes [#434](https://github.com/hyperi-io/scalo-py/issues/434)
* **secrets:** never serve a rejected secret as the stale value ([33ead23](https://github.com/hyperi-io/scalo-py/commit/33ead2301b43b7afadc4ce580aab82f942879f23))

## [2.32.65](https://github.com/hyperi-io/scalo-py/compare/v2.32.64...v2.32.65) (2026-12-30)

### Bug Fixes

* **cli:** log a crash with its traceback ([efeea3d](https://github.com/hyperi-io/scalo-py/commit/efeea3d691aab74d4a7c2a82ff1996730a01d4d7))
* **cli:** mask a stderr error by the app's own rules ([e61144e](https://github.com/hyperi-io/scalo-py/commit/e61144ec55a29551b0d63cc190b9bd6187f9565e))
* **cli:** report a crashed thread on stderr ([ce1b481](https://github.com/hyperi-io/scalo-py/commit/ce1b48142f2aa6b9151a3b62efc6caecaac8f091))
* **config:** call callbacks with the newest data last ([0340964](https://github.com/hyperi-io/scalo-py/commit/0340964540842abde5309bb9550b2d55843fc988))
* **config:** report table files and fix push logging ([5a6e352](https://github.com/hyperi-io/scalo-py/commit/5a6e352d9c948f37b65daf25807369c3281e12a5))
* **deps:** vendor scalo-rs v2.15.2 ([396959b](https://github.com/hyperi-io/scalo-py/commit/396959bc9ef2c492fd09abe897c1ed50e83c722c))
* **deps:** vendor scalo-rs v2.15.3 ([8490c95](https://github.com/hyperi-io/scalo-py/commit/8490c959f2e629c8dee861c0efa62caaac11bc1f))
* **http:** read a declared size with leading zeros ([8c02c82](https://github.com/hyperi-io/scalo-py/commit/8c02c82591437c55a256d332e14290f5289a27de))
* **http:** reject replies with a declared size over the limit ([f71ca5e](https://github.com/hyperi-io/scalo-py/commit/f71ca5ecdd49800348798ede77a58f7c68e06363))
* **kafka:** add a project Kafka provider ([c20d393](https://github.com/hyperi-io/scalo-py/commit/c20d393d54c54c2380691f90a4491c9d73dc5fb9)), references [#352](https://github.com/hyperi-io/scalo-py/issues/352)
* **kafka:** raise KafkaAdminError for a failed topic list ([e22b9b4](https://github.com/hyperi-io/scalo-py/commit/e22b9b4138aaee0bd36c21ca9828de8b161806a5))
* **kafka:** raise when a partition's offset read fails ([aaa8a66](https://github.com/hyperi-io/scalo-py/commit/aaa8a663c965152eb744f8a0338c255b5fa00aef))
* **logger:** add a project log scrubber ([79197e7](https://github.com/hyperi-io/scalo-py/commit/79197e791ec87f94e59ee5f8e0093bca7e531585)), references [#352](https://github.com/hyperi-io/scalo-py/issues/352)
* **metrics:** add a project metrics backend ([2145341](https://github.com/hyperi-io/scalo-py/commit/21453412511fde320d1de8e88bcd959e0cf9be00)), references [#352](https://github.com/hyperi-io/scalo-py/issues/352)
* **metrics:** report a backend that fails at exit ([2aed56f](https://github.com/hyperi-io/scalo-py/commit/2aed56fc5f45c1206c9f08095c7832cbfa9e12f2))
* **plugins:** check more plug-in behaviour ([a6f61b1](https://github.com/hyperi-io/scalo-py/commit/a6f61b198918964b87eb92eced9b75082852263c))
* **secrets:** add a project secrets provider ([9524368](https://github.com/hyperi-io/scalo-py/commit/9524368dc7b7a58d6a69b930e7642b1c7fcf2f42)), references [#352](https://github.com/hyperi-io/scalo-py/issues/352)
* **secrets:** read section keys in any case ([23f7f70](https://github.com/hyperi-io/scalo-py/commit/23f7f701e83f4cdb4bdc39aad2b36447ab48a7f7))

## [2.32.64](https://github.com/hyperi-io/scalo-py/compare/v2.32.63...v2.32.64) (2026-12-29)

### Bug Fixes

* **metrics:** report a systemd service's own limits ([5ac3c3d](https://github.com/hyperi-io/scalo-py/commit/5ac3c3d3c0efac5de28f703249c26449dd623a63))
* **tls:** warn about each certificate near its expiry ([64b26ed](https://github.com/hyperi-io/scalo-py/commit/64b26ed8b1a7141e71b938df613a313192e696ec))

## [2.32.63](https://github.com/hyperi-io/scalo-py/compare/v2.32.62...v2.32.63) (2026-12-29)

### Bug Fixes

* **deps:** vendor scalo-rs v2.14.92 ([58ad815](https://github.com/hyperi-io/scalo-py/commit/58ad81582461f4347f8c17f9123c3086879e966d))
* **deps:** vendor scalo-rs v2.15.0 ([c63e584](https://github.com/hyperi-io/scalo-py/commit/c63e584411058f382fb451548dcb841bbf41b06f))
* **deps:** vendor scalo-rs v2.15.1 ([f185425](https://github.com/hyperi-io/scalo-py/commit/f18542571dc06fe5281c4547ccf1ed1426bc5ecd))
* **test-support:** retry start when a port is taken ([1d259f0](https://github.com/hyperi-io/scalo-py/commit/1d259f05d9868dd6b703652b4366994d90735c70))

## [2.32.62](https://github.com/hyperi-io/scalo-py/compare/v2.32.61...v2.32.62) (2026-12-28)

### Bug Fixes

* **tls:** report when a listener's certificates expire ([ee2ef05](https://github.com/hyperi-io/scalo-py/commit/ee2ef05bbfbc77f0d27810e9913a4425f5d9254c))

## [2.32.61](https://github.com/hyperi-io/scalo-py/compare/v2.32.60...v2.32.61) (2026-12-27)

### Bug Fixes

* **deployment:** return no APT package for scalo-rs features ([63e8fde](https://github.com/hyperi-io/scalo-py/commit/63e8fded4fac0ae728e8094ef17a4cf710e68665))
* **deps:** vendor scalo-rs v2.14.91 ([2762283](https://github.com/hyperi-io/scalo-py/commit/2762283ecf31865ebf1346d2dedd842b22d2626e))
* **otel:** send endpoints that forward by query as written ([171a394](https://github.com/hyperi-io/scalo-py/commit/171a394dbdac1fd6ed17d5b2836e81e4dc93abc2))

## [2.32.60](https://github.com/hyperi-io/scalo-py/compare/v2.32.59...v2.32.60) (2026-12-27)

### Bug Fixes

* **deployment:** rename the Kafka start script into place ([e67379a](https://github.com/hyperi-io/scalo-py/commit/e67379aedb50d07c44cfd0ad59fbdb7c2a970aee))
* **deployment:** require a .gpg path for an APT repo's keyring ([5c4cef0](https://github.com/hyperi-io/scalo-py/commit/5c4cef0f24ca29f23a71c0f9e3945bd9f90bf0b2))
* **deps:** vendor scalo-rs v2.14.88 ([0174a0e](https://github.com/hyperi-io/scalo-py/commit/0174a0e85854a6251e183e5f26e8c0f5e909bd99))
* **deps:** vendor scalo-rs v2.14.89 ([aacd1fc](https://github.com/hyperi-io/scalo-py/commit/aacd1fc80f5fcac4f351ffbcc7f8264f34e1bcd1))
* **deps:** vendor scalo-rs v2.14.90 ([0fa18ad](https://github.com/hyperi-io/scalo-py/commit/0fa18ad4c8d7536289674174f738accb7db093d6))
* **metrics:** push metrics with no unit ([5463681](https://github.com/hyperi-io/scalo-py/commit/546368138db0c69b6d3002e6669da031a1daf783))
* **otel:** put the OTLP signal path before a query ([3b41b51](https://github.com/hyperi-io/scalo-py/commit/3b41b51c0154b8b633659039fbe5c92afd63b47a))

## [2.32.59](https://github.com/hyperi-io/scalo-py/compare/v2.32.58...v2.32.59) (2026-12-27)

### Bug Fixes

* **cli:** stop a generated CLI calling a repeated write safe ([c445267](https://github.com/hyperi-io/scalo-py/commit/c44526703ce804d5ee47ebe2ee3ca35f952efea1))
* **config:** stop a merge from changing a second key on a YAML anchor ([79b6ea6](https://github.com/hyperi-io/scalo-py/commit/79b6ea62060c2b87c6c77d2ac35d1449862771a3))
* **deployment:** give the errors and versions without pydantic ([b62dd0f](https://github.com/hyperi-io/scalo-py/commit/b62dd0fafec65f3183ded0d411ca1343400d5065))
* **http:** move to httpx2 and limit a response's size ([5e2f330](https://github.com/hyperi-io/scalo-py/commit/5e2f3306c3c2b7f73010a9c8d2c4c5e66ded9e18))
* **secrets:** correct provider listing and error handling ([ba6e611](https://github.com/hyperi-io/scalo-py/commit/ba6e611211e6984725ace09096c4f89975cacc64))

## [2.32.58](https://github.com/hyperi-io/scalo-py/compare/v2.32.57...v2.32.58) (2026-12-26)

### Bug Fixes

* **deployment:** fetch an APT repo's signing key in a separate stage ([2e2f609](https://github.com/hyperi-io/scalo-py/commit/2e2f609176c21d7c033ec800f716a5a4635a34f1))
* **deployment:** reject APT repos that share a keyring name ([152e879](https://github.com/hyperi-io/scalo-py/commit/152e879d53e5eab28d84f9ac30209fa191084ab2))
* **deployment:** trust only the pinned key of an APT repo ([6760fc6](https://github.com/hyperi-io/scalo-py/commit/6760fc625f4a9cf01017065120740d7ac2d12e26))
* **deps:** raise grippo to 0.5.12 ([af80071](https://github.com/hyperi-io/scalo-py/commit/af80071a2ad811ba0daff2e8b35f09dac69b3091))
* **kafka:** set fetch queue backoff to 50 ms ([a0f62e5](https://github.com/hyperi-io/scalo-py/commit/a0f62e5d62fd257c7e440a60c7981b7ce0085aab))

## [2.32.57](https://github.com/hyperi-io/scalo-py/compare/v2.32.56...v2.32.57) (2026-12-26)

### Bug Fixes

* **cli:** add ServiceApp.metrics() ([2241387](https://github.com/hyperi-io/scalo-py/commit/224138733ac8dbbcf6344f113c2560a6dab3952c))
* **cli:** drop the log level and environment defaults ([712d513](https://github.com/hyperi-io/scalo-py/commit/712d5130cd13131b94686d755a2f712a46a2695a))
* **config:** use /tmp when no temp directory is writable ([18c4eba](https://github.com/hyperi-io/scalo-py/commit/18c4ebabca00a1cf6ff16dacb1339371783b16af))
* **deployment:** leave curl out of a production image ([a950c1e](https://github.com/hyperi-io/scalo-py/commit/a950c1e8cb660591c9f22b9dd9f6b000db162708))
* **deployment:** name the call that writes a Dockerfile ([002e0e8](https://github.com/hyperi-io/scalo-py/commit/002e0e82d90e656013c1453f3e1a2558fe75e78f))
* **deployment:** write entrypoint arguments and license files right ([b01799f](https://github.com/hyperi-io/scalo-py/commit/b01799f853acad99b8e3560a585e7fa8562d0e0b))
* **deps:** vendor scalo-rs v2.14.87 ([f125f92](https://github.com/hyperi-io/scalo-py/commit/f125f92af99e78608b44e94e0c5c75f724b351ef))
* **health:** print no traceback when a probe closes early ([9d13bcd](https://github.com/hyperi-io/scalo-py/commit/9d13bcd6adaa4985f144fd862f50462af3e9b93d))
* **kafka:** raise ProfileUnavailableError when TLS floor write fails ([c5228d8](https://github.com/hyperi-io/scalo-py/commit/c5228d8a59360a0746121a08614be664edf21773))
* **logger:** count an empty logging variable as unset ([d962448](https://github.com/hyperi-io/scalo-py/commit/d96244870defc025d5747ad38bec7e196802e99f))
* **logger:** elide only long digit runs in a cut record ([a3e0069](https://github.com/hyperi-io/scalo-py/commit/a3e0069bf5e65a90fea177df7ce6e5d34fcbaefa))
* **logger:** keep a cut record within a small line limit ([83df04f](https://github.com/hyperi-io/scalo-py/commit/83df04f5013babc81dbacfde2f31c30c5bce22a1))
* **logger:** scrub a message with its fields ([e9bde9a](https://github.com/hyperi-io/scalo-py/commit/e9bde9a388228b3fe6feb7e1585aec2467141374))
* **runtime:** reject a temp directory another user owns ([eb858e2](https://github.com/hyperi-io/scalo-py/commit/eb858e291621a9671cb64e609e08f59507ac698c))
* **secrets:** limit the reads batch_get has in flight ([7e04895](https://github.com/hyperi-io/scalo-py/commit/7e048950968c9da8f96bda6dcde5398a4e0728fa))

## [2.32.56](https://github.com/hyperi-io/scalo-py/compare/v2.32.55...v2.32.56) (2026-12-26)

### Bug Fixes

* **cli:** check a setting's range as well as its type ([dbe29a3](https://github.com/hyperi-io/scalo-py/commit/dbe29a34e285f30fd39d326ff9eb495b596164ed))
* **cli:** check the OTLP tls sections in config-check ([af88a58](https://github.com/hyperi-io/scalo-py/commit/af88a587ab2690d7b9da0a54442117a05042cdb1))
* **cli:** drop the leading hyphen from an acronym's command name ([5cb912d](https://github.com/hyperi-io/scalo-py/commit/5cb912db1bd9a8ca2b3c644a2386a74eb5e0e877))
* **cli:** prefer an exact path name over one stripped to match it ([cb20432](https://github.com/hyperi-io/scalo-py/commit/cb20432d988bd95a14687613ef2c2785340f56e2))
* **cli:** report a setting that can't be read ([5add304](https://github.com/hyperi-io/scalo-py/commit/5add3040628fbf460e0028726ae5a36140d30102))
* **deps:** raise grippo to 0.5.11 ([36e9217](https://github.com/hyperi-io/scalo-py/commit/36e9217c349637e4845c63c29338540e293bf01f))
* **deps:** update the Kafka test broker to 4.3.2 ([70b99be](https://github.com/hyperi-io/scalo-py/commit/70b99be9bb3445a7b0d1f8dc8f22f4535d1c5bf4))
* **deps:** vendor scalo-rs v2.14.86 ([a3f36fe](https://github.com/hyperi-io/scalo-py/commit/a3f36fe4c7d23379bc5e674929bf1351bd49575d))
* **kafka:** raise when a broker rejects part of an offset reset ([616c25a](https://github.com/hyperi-io/scalo-py/commit/616c25ac40e494457f744aa06572bdb0c5f2cb6d))
* **kafka:** read offsets with no consumer group ([21cf22f](https://github.com/hyperi-io/scalo-py/commit/21cf22f0f2fa0b26b1b281c6a0410b6ec552f419))
* **kafka:** return an empty result for no partitions ([4762847](https://github.com/hyperi-io/scalo-py/commit/476284735def695dfd4a600bbdbcdd8d6141be22))
* **logger:** cap a record's text before scrubbing ([ee77089](https://github.com/hyperi-io/scalo-py/commit/ee770891f006f92aa682747e9af181801cc8d606))
* **logger:** escape bidi and traceback controls in text logs ([0db0cd0](https://github.com/hyperi-io/scalo-py/commit/0db0cd01bfd37d400edc93e33979076ab8fede1e)), references [#237](https://github.com/hyperi-io/scalo-py/issues/237)
* **logger:** flush the file and GitHub Actions sinks ([a5d1ead](https://github.com/hyperi-io/scalo-py/commit/a5d1eadc3f96f01bec201266de27912142524d80))
* **logger:** forget a flush() that timed out ([765bf60](https://github.com/hyperi-io/scalo-py/commit/765bf60cf490be57294b042a417654c720b532d6))
* **logger:** indent the traceback in a text log ([218df92](https://github.com/hyperi-io/scalo-py/commit/218df92fefc3cb5e320d8b3467e68e1b042521aa)), closes [#237](https://github.com/hyperi-io/scalo-py/issues/237)
* **logger:** show a warning about the log settings on a second setup() ([e2bfd9f](https://github.com/hyperi-io/scalo-py/commit/e2bfd9f86f421057bbd9fe7e8d0840fb532c6799))
* **metrics:** drop a removed gauge series for good ([20d9fe8](https://github.com/hyperi-io/scalo-py/commit/20d9fe8dc39fd9908f3c20046041a46cc48ca559))
* **metrics:** log no error for a backend nobody chose ([d57254a](https://github.com/hyperi-io/scalo-py/commit/d57254a9a814bee8b56cc9998d0d541d8c008d6b))
* **metrics:** match prometheus_client on OpenTelemetry ([3e7521f](https://github.com/hyperi-io/scalo-py/commit/3e7521f5fe1f7ebf28de44f79176fadd19dcc876)), closes [#59](https://github.com/hyperi-io/scalo-py/issues/59) [#354](https://github.com/hyperi-io/scalo-py/issues/354)
* **metrics:** match prometheus_client when a gauge series is removed ([8952a95](https://github.com/hyperi-io/scalo-py/commit/8952a95fd2c0ab18f77fac15e9aa55cef3ecbbfd))
* **otel:** export over https on scalo's TLS profile ([62ede6a](https://github.com/hyperi-io/scalo-py/commit/62ede6a44c20bcc9ddba5dd52a52a0a6d69bc336))
* **readme:** "Why not just call it what it is? Thanks Lee" ([deb5049](https://github.com/hyperi-io/scalo-py/commit/deb504957dd025b2faa897174d62c553723a81bf))
* **resilience:** keep an old call from reopening an outage in the log ([e8f5386](https://github.com/hyperi-io/scalo-py/commit/e8f5386a8bb9091ec2b28af8c081188153bfdd1c))
* **resilience:** log an outage once ([f11d6f4](https://github.com/hyperi-io/scalo-py/commit/f11d6f4d4673e2767316bdc5fd400f29bbb06769))
* **resilience:** log the error when a call gives up as others succeed ([3dad781](https://github.com/hyperi-io/scalo-py/commit/3dad78156bd1a24af6d6261109b5e251b8564372))
* **secrets:** run secret file calls off the event loop ([74a69f9](https://github.com/hyperi-io/scalo-py/commit/74a69f9e80e491975591113d646c7648d4ddd839))
* **tls:** keep what an app adds to a server context over a reload ([22861b0](https://github.com/hyperi-io/scalo-py/commit/22861b05e560b794957418a3a1400c363f9896a6))
* **tls:** read a renewed certificate in the OTLP http exporter ([f1a489f](https://github.com/hyperi-io/scalo-py/commit/f1a489ffa8675e0221ac12d60346aea03c4d911f))
* **tls:** serve a renewed certificate without a restart ([5c22357](https://github.com/hyperi-io/scalo-py/commit/5c22357aad6e25f344be644f9aad25dd65261050))

## [2.32.55](https://github.com/hyperi-io/scalo-py/compare/v2.32.54...v2.32.55) (2026-12-22)

### Bug Fixes

* **deployment:** pin the default base image by digest ([4a03d6c](https://github.com/hyperi-io/scalo-py/commit/4a03d6ce59027d43a2d88a0461681c0f05e1fdec))

## [2.32.54](https://github.com/hyperi-io/scalo-py/compare/v2.32.53...v2.32.54) (2026-12-22)

### Bug Fixes

* **deployment:** build images on Ubuntu 26.04 ([d3aa477](https://github.com/hyperi-io/scalo-py/commit/d3aa4779abf62cec3b3a97de8ab8d0de2d7f3189))
* **kafka:** keep the system CAs beside ca_paths ([789204f](https://github.com/hyperi-io/scalo-py/commit/789204f5d1c38eebd85ed224dd41aa70f8594c2a))

## [2.32.53](https://github.com/hyperi-io/scalo-py/compare/v2.32.52...v2.32.53) (2026-12-22)

### Bug Fixes

* **cli:** name the settings files in config-check ([d749ef8](https://github.com/hyperi-io/scalo-py/commit/d749ef8a59c281dc23a7e4b4dba0746634927fce))
* **config:** load dulwich, grippo and loguru at first use ([ee0e131](https://github.com/hyperi-io/scalo-py/commit/ee0e1313cbb9d995f71c84c1ab25f03d6dde3947))
* **config:** parse settings files through libyaml ([e44ecbe](https://github.com/hyperi-io/scalo-py/commit/e44ecbe62e554b6db812e34755ff375fc724dc78))
* **config:** replace a list set by a DYNACONF_ variable ([906e030](https://github.com/hyperi-io/scalo-py/commit/906e030b81bad2d2ac0b395a9801ec047aaa6198))

## [2.32.52](https://github.com/hyperi-io/scalo-py/compare/v2.32.51...v2.32.52) (2026-12-22)

### Bug Fixes

* **deployment:** comment out the ports key above conditional ports ([04e76d3](https://github.com/hyperi-io/scalo-py/commit/04e76d3e383537695998e147b793b45a73c323e3))
* **deps:** pin the shared fixtures to scalo-rs 2.14.85 ([2b38ee8](https://github.com/hyperi-io/scalo-py/commit/2b38ee88877419412c806ff8ab0165faef887f38))
* **logger:** keep a message field and cut the longest string first ([64291c8](https://github.com/hyperi-io/scalo-py/commit/64291c82f65428299c0151b3c82aa2a3385dd9c6))
* **secrets:** key the disk cache by principal ([5f7f3e9](https://github.com/hyperi-io/scalo-py/commit/5f7f3e942300778908232a4b210ba1ecdf9bcbb6))
* **secrets:** trim the OpenBao namespace ([0e1232a](https://github.com/hyperi-io/scalo-py/commit/0e1232ad1a588d1297e6dbbaaa4cebc1834b9329))

## [2.32.51](https://github.com/hyperi-io/scalo-py/compare/v2.32.50...v2.32.51) (2026-12-22)

### Bug Fixes

* **config:** parse an unchanged YAML file once per process ([2bb084d](https://github.com/hyperi-io/scalo-py/commit/2bb084d4ae7a11e836b3f584bc71a565a95b5b6a))
* **kafka:** read a percent sign in an INI password as written ([34f7147](https://github.com/hyperi-io/scalo-py/commit/34f71472abbfa6c4176e02e932943255b9d08865))
* read .env, registry text and cluster names as documented ([64e572f](https://github.com/hyperi-io/scalo-py/commit/64e572fea98fa50748db6ee420826b98b40c9532))
* **security:** keep config values out of load_typed errors ([87d24b6](https://github.com/hyperi-io/scalo-py/commit/87d24b6a70d4fd374daa3bd4b01f7b71e09f8eb4))
* **security:** keep config values out of YAML errors ([eefaa81](https://github.com/hyperi-io/scalo-py/commit/eefaa81a82fdca356a5174ffd7c50352ba4e274e))

## [2.32.50](https://github.com/hyperi-io/scalo-py/compare/v2.32.49...v2.32.50) (2026-12-22)

### Bug Fixes

* **api:** settle tasks and fix responses ([2c84df6](https://github.com/hyperi-io/scalo-py/commit/2c84df6f82a869c202b39a1083128e81378cb319))
* **cli:** print errors whole and guard spec calls ([ca8ff02](https://github.com/hyperi-io/scalo-py/commit/ca8ff028f292968f2eab454fbc269906fa98b3ef))
* **concurrency:** stop spinning while waiting on cancellation ([37f1fdf](https://github.com/hyperi-io/scalo-py/commit/37f1fdf97db9e075dc791e68e7639ba9445fa454))
* **config:** preserve data during merges and writes ([97a6c7f](https://github.com/hyperi-io/scalo-py/commit/97a6c7f58c4c309b03c65a12b3f984c9f68152b7))
* **config:** switch branches cleanly and expand targets ([f040af4](https://github.com/hyperi-io/scalo-py/commit/f040af43c6adf72a5c26becf4a61236ccf9ecbeb))
* **ddl:** quote a cluster name with a hyphen ([3dfe602](https://github.com/hyperi-io/scalo-py/commit/3dfe602535e56b76906fe7ce0b14e4e836d8c33d))
* **deployment:** follow a port's protocol and condition ([7bd434e](https://github.com/hyperi-io/scalo-py/commit/7bd434e63414a5fa85c1838fd26d82f48694b46d))
* **health:** keep one event loop for each probe ([af2d6de](https://github.com/hyperi-io/scalo-py/commit/af2d6de1226161037af8c80ae0c8daa5c667a295))
* **http:** split origins and replace headers ([5320c14](https://github.com/hyperi-io/scalo-py/commit/5320c1497772e68aabf98951f038b4f195867d8e))
* **kafka:** move every partition on a timestamp reset ([b482e42](https://github.com/hyperi-io/scalo-py/commit/b482e427d535d21913b0ede53f95b1f05a7ff0e5))
* **kafka:** send topic config changes in the form librdkafka takes ([bb1df92](https://github.com/hyperi-io/scalo-py/commit/bb1df92a68d151f7cfce8778523c4aff1657d5bf))
* **logger:** mask formatted records and traces ([5418c0b](https://github.com/hyperi-io/scalo-py/commit/5418c0bb76c9ce6d00d17c8e49c8000f65a25fcd))
* **mcp:** preview the resource a write names ([87e15d3](https://github.com/hyperi-io/scalo-py/commit/87e15d38724579226048a6c14f04b5857529914d))
* **metrics:** count each manager's database queries as its own ([128a2e6](https://github.com/hyperi-io/scalo-py/commit/128a2e6839beeb8b9aa4ccde57d76e53738b8628))
* **metrics:** keep the scrape and handles intact ([a209867](https://github.com/hyperi-io/scalo-py/commit/a209867b5504b284757a78dc65ec4567cb6cd244))
* **outbound:** reject encoded and metadata hosts ([18a701d](https://github.com/hyperi-io/scalo-py/commit/18a701dd6b6c19e72ce4c5c7d91c44dff391cffa))
* **resilience:** share one outage between callers ([dbd7598](https://github.com/hyperi-io/scalo-py/commit/dbd75986d158a0a383fcd3a65e7a26d9ec486eba))
* **secrets:** correct AWS, GCP and file provider results ([8749839](https://github.com/hyperi-io/scalo-py/commit/8749839041ab809ab2dc22914d6dde8798721174))
* **secrets:** stop token leaks and stale denied reads ([8028a6a](https://github.com/hyperi-io/scalo-py/commit/8028a6a8573176da63e0faf0a630d1d08a17f324))
* **secrets:** survive cache, loop and config faults ([d0ace9c](https://github.com/hyperi-io/scalo-py/commit/d0ace9c83ed18aa26901451ad728687a74e4d789))
* **tracing:** honour OTEL_SERVICE_NAME ([cd6e59d](https://github.com/hyperi-io/scalo-py/commit/cd6e59dfa213bdb259fc031a345577969e6284b9))
* **version-check:** default on a bad timeout ([405d6b2](https://github.com/hyperi-io/scalo-py/commit/405d6b2f6d9445e4327a461a5dc030d1d5611f50))

## [2.32.49](https://github.com/hyperi-io/scalo-py/compare/v2.32.48...v2.32.49) (2026-12-22)

### Bug Fixes

* **deps:** require grippo 0.5.10 ([#353](https://github.com/hyperi-io/scalo-py/issues/353)) ([ede68d3](https://github.com/hyperi-io/scalo-py/commit/ede68d3b92a1d1e9c325b5aa35c0aac848f1ed79))

## [2.32.48](https://github.com/hyperi-io/scalo-py/compare/v2.32.47...v2.32.48) (2026-12-20)

### Bug Fixes

* **deps:** require grippo 0.5.9 ([f9f61b3](https://github.com/hyperi-io/scalo-py/commit/f9f61b33d620d24c3e66c03cf9328ade99de224b))

## [2.32.47](https://github.com/hyperi-io/scalo-py/compare/v2.32.46...v2.32.47) (2026-12-20)

### Bug Fixes

* **deps:** require grippo 0.5.8 ([3304658](https://github.com/hyperi-io/scalo-py/commit/33046582c61e0ea84035c2ff23e53763c2bc8d61))

## [2.32.46](https://github.com/hyperi-io/scalo-py/compare/v2.32.45...v2.32.46) (2026-12-20)

### Bug Fixes

* **deployment:** fetch a pinned add-on binary into the image ([b4eb82d](https://github.com/hyperi-io/scalo-py/commit/b4eb82d2bf632385de51ff59f2edf0147db35b0c)), closes [#940](https://github.com/hyperi-io/scalo-py/issues/940) [#940](https://github.com/hyperi-io/scalo-py/issues/940)

## [2.32.45](https://github.com/hyperi-io/scalo-py/compare/v2.32.44...v2.32.45) (2026-12-20)

### Bug Fixes

* **deps:** require grippo 0.5.7 ([5a9bc1f](https://github.com/hyperi-io/scalo-py/commit/5a9bc1faa583d706af32e2e91aa5dbb9cc98ad82))

## [2.32.44](https://github.com/hyperi-io/scalo-py/compare/v2.32.43...v2.32.44) (2026-12-19)

### Bug Fixes

* **deps:** require grippo 0.5.6 and use its line-break escape ([c64a67a](https://github.com/hyperi-io/scalo-py/commit/c64a67aebf5d853ff7fd720df43448ebcf3c2cf2))

## [2.32.43](https://github.com/hyperi-io/scalo-py/compare/v2.32.42...v2.32.43) (2026-12-19)

### Bug Fixes

* **deployment:** retry a shared service create when its pull times out ([9a59bec](https://github.com/hyperi-io/scalo-py/commit/9a59becc1d19059ced351670f84475581339ba53))
* **deps:** require grippo 0.5.5 so log prose stays unmasked ([c569c6d](https://github.com/hyperi-io/scalo-py/commit/c569c6d420214616ba07e7df7d9d400f40430b34))

## [2.32.42](https://github.com/hyperi-io/scalo-py/compare/v2.32.41...v2.32.42) (2026-12-19)

### Bug Fixes

* **deployment:** blank a secret's default in the config schema ([1b6f5ca](https://github.com/hyperi-io/scalo-py/commit/1b6f5caaa5daa210666c922a0d4a03716f96f59b))

## [2.32.41](https://github.com/hyperi-io/scalo-py/compare/v2.32.40...v2.32.41) (2026-12-19)

### Bug Fixes

* **deps:** pin scalo-rs fixtures at 303c4844 for public-rest ([ac8feec](https://github.com/hyperi-io/scalo-py/commit/ac8feec76f468415ef6c6118f724044f1427a2e9))
* **deps:** update the ClickHouse test image to 26.3.77.6 ([4e71cca](https://github.com/hyperi-io/scalo-py/commit/4e71ccaae2464fab59d78f72abaca9a314478d81))
* **kafka:** treat empty flat Kafka env vars as unset ([37b751c](https://github.com/hyperi-io/scalo-py/commit/37b751c9793d597c0ccfa55a5f8529b59a4012b2))

## [2.32.40](https://github.com/hyperi-io/scalo-py/compare/v2.32.39...v2.32.40) (2026-12-19)

### Bug Fixes

* **concurrency:** wait for run_blocking's thread on a native cancel ([86a75d4](https://github.com/hyperi-io/scalo-py/commit/86a75d4bcfb72418f500251a8127ecea1cd0435b))
* **crypto:** add the public-rest TLS exception ([7d51575](https://github.com/hyperi-io/scalo-py/commit/7d5157596855c960f9a657b3ec6417e2f6c71746))

## [2.32.39](https://github.com/hyperi-io/scalo-py/compare/v2.32.38...v2.32.39) (2026-12-19)

### Bug Fixes

* add platform helpers from dfe-engine and spread reconnect retries ([3435181](https://github.com/hyperi-io/scalo-py/commit/343518142124048b499df89ee4ee7108970758b5))

## [2.32.38](https://github.com/hyperi-io/scalo-py/compare/v2.32.37...v2.32.38) (2026-12-19)

### Bug Fixes

* **api:** add a task runner, merge_patch and secret minting ([c416ed3](https://github.com/hyperi-io/scalo-py/commit/c416ed32d21ca586151ffc45212c1eca499e54af)), closes [#300](https://github.com/hyperi-io/scalo-py/issues/300) [#301](https://github.com/hyperi-io/scalo-py/issues/301)

## [2.32.37](https://github.com/hyperi-io/scalo-py/compare/v2.32.36...v2.32.37) (2026-12-19)

### Bug Fixes

* **api:** add HTTP helpers from dfe-engine ([58c0ce3](https://github.com/hyperi-io/scalo-py/commit/58c0ce3caac55a2ec5bdf344ea4fadda4a239a24)), closes [#297](https://github.com/hyperi-io/scalo-py/issues/297) [#298](https://github.com/hyperi-io/scalo-py/issues/298)

## [2.32.36](https://github.com/hyperi-io/scalo-py/compare/v2.32.35...v2.32.36) (2026-12-19)

### Bug Fixes

* add typed config, empty env values and a breaker classifier ([632c575](https://github.com/hyperi-io/scalo-py/commit/632c5754b4ca2a6804234de8be3752305161f388))

## [2.32.35](https://github.com/hyperi-io/scalo-py/compare/v2.32.34...v2.32.35) (2026-12-19)

### Bug Fixes

* add whole-table store writes, Backoff and a null metrics manager ([34e5849](https://github.com/hyperi-io/scalo-py/commit/34e5849fc03044b62ebcaca0f7c1fc276d0a6787))

## [2.32.34](https://github.com/hyperi-io/scalo-py/compare/v2.32.33...v2.32.34) (2026-12-19)

### Bug Fixes

* bound YAML alias replay and fix dfe-engine gaps ([ae1430b](https://github.com/hyperi-io/scalo-py/commit/ae1430be2fda6ed0dd205a42476dca706dff23c0))

## [2.32.33](https://github.com/hyperi-io/scalo-py/compare/v2.32.32...v2.32.33) (2026-12-18)

### Bug Fixes

* **deployment:** copy readme and licence files into the builder stage ([7d23e5e](https://github.com/hyperi-io/scalo-py/commit/7d23e5ec4bf3523516adf27a16d18dc4a94560b0))

## [2.32.32](https://github.com/hyperi-io/scalo-py/compare/v2.32.31...v2.32.32) (2026-12-18)

### Bug Fixes

* clamp the pressure snapshot and accept a missing secrets config ([b7cb44d](https://github.com/hyperi-io/scalo-py/commit/b7cb44de8418a81c70e83d15b2a84da474eb58f6))
* **config:** hold the no-prefix warning until logging is set up ([af6d9c1](https://github.com/hyperi-io/scalo-py/commit/af6d9c1c940bdbf1243f58ee0b03812cc0faf11a))
* **deployment:** point AppProjectContract's docstring at artefacts.md ([6c099e5](https://github.com/hyperi-io/scalo-py/commit/6c099e5c4d402c9da76247dc72abd6bde46f2460))

## [2.32.31](https://github.com/hyperi-io/scalo-py/compare/v2.32.30...v2.32.31) (2026-12-18)

### Bug Fixes

* **logger:** record the caller's location in scalo.logger.info ([5c9a48d](https://github.com/hyperi-io/scalo-py/commit/5c9a48dfa363589bfa8bb0ecf4b40cafa30b2e00))

## [2.32.30](https://github.com/hyperi-io/scalo-py/compare/v2.32.29...v2.32.30) (2026-12-18)

### Bug Fixes

* **config:** match scalo-rs on env vars and log queue drops ([ecd9d67](https://github.com/hyperi-io/scalo-py/commit/ecd9d67e88f7dc76f0749bee1a4979f773f56276))
* move CEL transpiling and rules field reads onto grippo ([ad3aac3](https://github.com/hyperi-io/scalo-py/commit/ad3aac363f97531d2a10713c09dd53bfbd2cc3a3))

## [2.32.29](https://github.com/hyperi-io/scalo-py/compare/v2.32.28...v2.32.29) (2026-12-17)

### Bug Fixes

* **config:** find URL user info with grippo ([85e57fc](https://github.com/hyperi-io/scalo-py/commit/85e57fc108aab87c19891b2f2a83679f3ab588e3))
* **logger:** buffer console log writes behind a bounded queue ([ed7f96a](https://github.com/hyperi-io/scalo-py/commit/ed7f96abe132c731cde4944f8bf018aa8c38b81b))
* **logger:** pass PII regions to grippo and count dropped fields ([ddf4864](https://github.com/hyperi-io/scalo-py/commit/ddf4864bdbb78ced17fd0a192827afd1c2042bc0))
* **logger:** run every scrub as a grippo policy ([c8a6058](https://github.com/hyperi-io/scalo-py/commit/c8a6058a5553b9a4ef3ed82b47ebbefa36011e65))
* **metrics:** shut each OTel metric reader down once at exit ([907ded6](https://github.com/hyperi-io/scalo-py/commit/907ded6ad7fdab08b6176ffadf774052976f213b))
* **otel:** send nothing from an exporter after its shutdown ([55f3ff3](https://github.com/hyperi-io/scalo-py/commit/55f3ff3633ea9438549eb8e6129d870c2a5a0b5d))
* **rules:** group when rows by target ([65e1129](https://github.com/hyperi-io/scalo-py/commit/65e11299f83f62735db9f9d46345ed2ed5a90ff6))

## [2.32.28](https://github.com/hyperi-io/scalo-py/compare/v2.32.27...v2.32.28) (2026-12-12)

### Bug Fixes

* **api:** publish list_query options in the spec ([4ae5f13](https://github.com/hyperi-io/scalo-py/commit/4ae5f139326d0ac23d105500287b25f9e80b27c0))

## [2.32.27](https://github.com/hyperi-io/scalo-py/compare/v2.32.26...v2.32.27) (2026-12-12)

### Bug Fixes

* **deps:** vendor scalo-rs v2.14.80 ([#306](https://github.com/hyperi-io/scalo-py/issues/306)) ([ab173ff](https://github.com/hyperi-io/scalo-py/commit/ab173ffc2c93b529346d516fbe2063dc25bd4048))
* keep env values as text past 128 levels ([ca971c1](https://github.com/hyperi-io/scalo-py/commit/ca971c1acec4a655f4418b27fffb159020b86716))
* **security:** cap all nesting in rule matches at 16 levels ([e94b40f](https://github.com/hyperi-io/scalo-py/commit/e94b40f07ab6d0b99ba5d81e5285c79ed8446095)), closes [#828](https://github.com/hyperi-io/scalo-py/issues/828)
* **security:** catch parsing errors and limit MCP request size ([eda76f0](https://github.com/hyperi-io/scalo-py/commit/eda76f058cfa73d68314ad289734cbbe6ea63f23))
* **security:** reject OpenBao responses with the wrong structure ([7532c0c](https://github.com/hyperi-io/scalo-py/commit/7532c0cc248c9d2d1b440a626d1699fcd84094b8))
* update ty rule names in ignore comments ([239bc7e](https://github.com/hyperi-io/scalo-py/commit/239bc7e07a8d288ccd87e4e108866447263b2e7e))

## [2.32.26](https://github.com/hyperi-io/scalo-py/compare/v2.32.25...v2.32.26) (2026-12-11)

### Bug Fixes

* **ci:** pick the scalo-rs pin bump runner by visibility ([d02ebe4](https://github.com/hyperi-io/scalo-py/commit/d02ebe446c95d5abf8dc5b65635f93451177e393))
* **ci:** turn off the uv cache in the scalo-rs pin bump ([8a023be](https://github.com/hyperi-io/scalo-py/commit/8a023be3ae9bfac4c14572807fc255b5bef7e0f2))
* **deps:** pin scalo-rs v2.14.79 ([758f5fd](https://github.com/hyperi-io/scalo-py/commit/758f5fd0e2f8178497e9b4d25ad31a00ed582dc0))
* **deps:** take grippo 0.4.3 ([f5c62d7](https://github.com/hyperi-io/scalo-py/commit/f5c62d7c0d2be58bda0c06741d875971a52575ef))

## [2.32.25](https://github.com/hyperi-io/scalo-py/compare/v2.32.24...v2.32.25) (2026-12-10)

### Bug Fixes

* **kafka:** check the TLS floor against librdkafka's ClientHello ([7c77a78](https://github.com/hyperi-io/scalo-py/commit/7c77a7888bbadfb6729c698cd6582d9604f56bd8))

## [2.32.24](https://github.com/hyperi-io/scalo-py/compare/v2.32.23...v2.32.24) (2026-12-09)

### Bug Fixes

* **deps:** lock grippo 0.4.2 ([a9e8d16](https://github.com/hyperi-io/scalo-py/commit/a9e8d16060e0ba1a7b81bb9003187d6591bff55c))
* **deps:** pin scalo-rs v2.14.77 ([bcefbd6](https://github.com/hyperi-io/scalo-py/commit/bcefbd672133c26cd21c2ed9fffcd4786ddfe68d))
* **test:** narrow catalogue.find before use ([90bee76](https://github.com/hyperi-io/scalo-py/commit/90bee76953a99f924996e0316b4f402bcd6a0357))

## [2.32.23](https://github.com/hyperi-io/scalo-py/compare/v2.32.22...v2.32.23) (2026-12-09)

### Bug Fixes

* **test:** run hash_cases from scalo-rs ([63a4a20](https://github.com/hyperi-io/scalo-py/commit/63a4a20fe5faf04425bf8fee515bc38609a11be5))
* **tls:** let an exception extend a published config ([c0197ae](https://github.com/hyperi-io/scalo-py/commit/c0197ae3f41bd516eaa72eb829abcb115291ece8))
* **tls:** reserve profile names as TLS exception names ([6112083](https://github.com/hyperi-io/scalo-py/commit/61120839ddda416fa061408e8e6ab7842951eaa3))

## [2.32.22](https://github.com/hyperi-io/scalo-py/compare/v2.32.21...v2.32.22) (2026-12-09)

### Bug Fixes

* **ci:** clear the ty and semgrep warnings on main ([2bc2471](https://github.com/hyperi-io/scalo-py/commit/2bc24711a71d8cf0bafb0b46ced6eff4a6bc409d)), closes [#278](https://github.com/hyperi-io/scalo-py/issues/278)
* **tls:** bind TLS exceptions to origins and TLS floors ([f40d017](https://github.com/hyperi-io/scalo-py/commit/f40d017b0dc857ba5a8b4d4a0ad5f4e29a4e1c98))

## [2.32.21](https://github.com/hyperi-io/scalo-py/compare/v2.32.20...v2.32.21) (2026-12-09)

### Bug Fixes

* **deps:** update dependencies to 9 Dec 2026 releases ([5cdd70c](https://github.com/hyperi-io/scalo-py/commit/5cdd70c66b9e85eb2a635f6dde1e314118c68c88))

## [2.32.20](https://github.com/hyperi-io/scalo-py/compare/v2.32.19...v2.32.20) (2026-12-08)

### Bug Fixes

* **test:** compare the test topic across two Kafka listings ([eb1605a](https://github.com/hyperi-io/scalo-py/commit/eb1605af8dd8add4ae4532acc1425ce60dd9a204))
* **tls:** default to cnsa2 with per-connection exceptions ([9d5ef61](https://github.com/hyperi-io/scalo-py/commit/9d5ef6160c4e6f7897fbc8b11cd8bdf51d0f8938))

## [2.32.19](https://github.com/hyperi-io/scalo-py/compare/v2.32.18...v2.32.19) (2026-12-08)

### Bug Fixes

* **ci:** run windows-import on the org runner map ([f29c1fb](https://github.com/hyperi-io/scalo-py/commit/f29c1fbf2cd9b786fd5a6f8e122e7a477bfe261c))
* **config:** reload a table rewritten within one mtime tick ([#271](https://github.com/hyperi-io/scalo-py/issues/271)) ([b8d99c9](https://github.com/hyperi-io/scalo-py/commit/b8d99c900bcb3d64067486dac6f0758d76adf2c8))
* **deployment:** size compose memory from the memory profile ([94b859c](https://github.com/hyperi-io/scalo-py/commit/94b859c100995d22eb3934bf1379796651326220))
* **deps:** pin the scalo-rs files to v2.14.72 ([f5e4fef](https://github.com/hyperi-io/scalo-py/commit/f5e4fef9d16ff7354729624b538e44af31f2a5bd))
* **deps:** raise filelock to 4.3.0 for 30 CVEs ([4a94c24](https://github.com/hyperi-io/scalo-py/commit/4a94c244f58c56b8f554529187a112ad0117ca31))
* **deps:** update clickhouse/clickhouse-server Docker tag to v26.3.76.2 ([34daadc](https://github.com/hyperi-io/scalo-py/commit/34daadc76d561fb2ecb59631b6e4a1f3ea580ef2))
* **deps:** update github-actions ([bab64d0](https://github.com/hyperi-io/scalo-py/commit/bab64d0c2560fd4161936e69c767ce38569264ac))
* **expression:** run CEL on grippo 0.4.0 ([03104a2](https://github.com/hyperi-io/scalo-py/commit/03104a2a2c329168aba7829f8317c1b12ab738fa)), closes [#259](https://github.com/hyperi-io/scalo-py/issues/259)
* **metrics:** keep the OTel provider up on stop_auto_update ([5b2ef82](https://github.com/hyperi-io/scalo-py/commit/5b2ef82683fcafd6091d0e306ae1540fa5a82952)), closes [#270](https://github.com/hyperi-io/scalo-py/issues/270)
* **tests:** reload changed settings before the next test ([8582a05](https://github.com/hyperi-io/scalo-py/commit/8582a0562b5a73b314e5880a3afab15e417fc926))

## [2.32.18](https://github.com/hyperi-io/scalo-py/compare/v2.32.17...v2.32.18) (2026-12-04)

### Bug Fixes

* **deps:** vendor scalo-rs v2.14.69 ([8fff03a](https://github.com/hyperi-io/scalo-py/commit/8fff03a15ab9181de5f3b173a0e61eb22798add9))
* **kafka:** check later client floors by TLS version and suites ([248d615](https://github.com/hyperi-io/scalo-py/commit/248d61578f31c207fc22f14a061764f8b246bd29))
* **kafka:** warn on TLS profile conflicts with an operator's file ([d2eaf87](https://github.com/hyperi-io/scalo-py/commit/d2eaf87611393a4c4a4da321dac55567030793bb))

## [2.32.17](https://github.com/hyperi-io/scalo-py/compare/v2.32.16...v2.32.17) (2026-12-04)

### Bug Fixes

* **cli:** escape server text in OpenAPI CLI error messages ([cf118e3](https://github.com/hyperi-io/scalo-py/commit/cf118e39b1e3ae6a101de0e86f261e5ff4d6ca85))
* **config:** apply dynaconf_merge marks across files ([8d0cf9d](https://github.com/hyperi-io/scalo-py/commit/8d0cf9d86c42ee92879bdcb5d6ed37a57d5eade3))
* **config:** match config names in ASCII case only ([a17d6cf](https://github.com/hyperi-io/scalo-py/commit/a17d6cf0250bfef541c5fb2566d3220ed9ce9f6f))
* **config:** read the settings' app_env as scalo-rs does ([4288c0a](https://github.com/hyperi-io/scalo-py/commit/4288c0aceb2eb74f076d90035e7115cb0400cb7a)), closes [#248](https://github.com/hyperi-io/scalo-py/issues/248)
* **config:** skip a directory-store table that isn't UTF-8 ([a6f8d63](https://github.com/hyperi-io/scalo-py/commit/a6f8d6306284b31d18e19b09b1afb3167539bb23))
* **config:** stop directory-store commits going into parent repos ([e9d8e23](https://github.com/hyperi-io/scalo-py/commit/e9d8e233b97bcaf3eee32571c39faf579c948fc7))
* **config:** treat non-UTF-8 env values as unset ([59273ca](https://github.com/hyperi-io/scalo-py/commit/59273cac03cd7954706e509b9d0d47a055dd9b45)), closes [hyperi-io/scalo-rs#729](https://github.com/hyperi-io/scalo-rs/issues/729)
* **crypto:** add server_ssl_context for TLS listeners ([03ae93c](https://github.com/hyperi-io/scalo-py/commit/03ae93c6c53291dc2be998a66c49d70ad6c49b1a)), closes [#246](https://github.com/hyperi-io/scalo-py/issues/246)
* **crypto:** name the TLS profiles standard, cnsa2 and cnsa2-strict ([05fe13f](https://github.com/hyperi-io/scalo-py/commit/05fe13f92825d78b543324ba00c0c0b3835b8b66))
* **crypto:** set each profile's suites, groups and signatures per context ([7e6c0ea](https://github.com/hyperi-io/scalo-py/commit/7e6c0ea140b15b95e2d85ee0e36ff5bd17822ed3))
* **deps:** move to grippo 0.3.0 ([5aa44fa](https://github.com/hyperi-io/scalo-py/commit/5aa44fa084c97fcc58893184ea18f6b0f7f3d365))
* **deps:** require grippo 0.3.1 ([2a5787b](https://github.com/hyperi-io/scalo-py/commit/2a5787ba7d242754be747a0d935a460a415ffa28))
* **deps:** vendor scalo-rs v2.14.68 ([845b71d](https://github.com/hyperi-io/scalo-py/commit/845b71d3d09f6a0f206e9db971d5130eb2505d11))
* **expression:** count string code points in size() ([636f748](https://github.com/hyperi-io/scalo-py/commit/636f7486485f7a39440220947d9928646e478275))
* **expression:** report a lone surrogate instead of raising ([6d23a85](https://github.com/hyperi-io/scalo-py/commit/6d23a85773d9ce857d1a5fb33d063c94b78928e9))
* **health:** send probe bodies as scalo-rs does ([426cce1](https://github.com/hyperi-io/scalo-py/commit/426cce1e4c8616d0a5bb7064a75b2425d45d803e))
* **http:** accept ASCII digits for Retry-After seconds ([b897081](https://github.com/hyperi-io/scalo-py/commit/b897081723239967fd1e4194eaf04d4ad88e73e6))
* **kafka:** add scalo-rs's tls section and TLS floor to Kafka configs ([cc84924](https://github.com/hyperi-io/scalo-py/commit/cc849244b2753ac1b3f3096ad418f8a998d203ad))
* **logger:** catch grippo scrubber build panics ([b422ade](https://github.com/hyperi-io/scalo-py/commit/b422adee71f9895a3988281c0eca6e4b28f58dcd))
* **logger:** reject custom credential names grippo can't match ([62ab161](https://github.com/hyperi-io/scalo-py/commit/62ab161edcaf83e3a95ed0f6e8a1d2184962d959))
* **logger:** stop a message forging text lines and CI commands ([4e5d19f](https://github.com/hyperi-io/scalo-py/commit/4e5d19f66acfd9b3455d4e74639fc9e42ee4a905))
* **logger:** write a record with a lone surrogate to the log file ([11d7f68](https://github.com/hyperi-io/scalo-py/commit/11d7f68ebb40436c05d7058377361713cdeeb31d))
* **metrics:** fix surrogate encoding and reject name collisions ([416b565](https://github.com/hyperi-io/scalo-py/commit/416b56504a7dd506056faa99231a57fbaddd9ee3))
* raise minimum Python version to 3.15 ([a5a2ab2](https://github.com/hyperi-io/scalo-py/commit/a5a2ab2cf82d3973a8f0727ee709d7bbab0d4ea3))
* **secrets:** derive the cache key with HKDF-SHA384 ([f7c4e8f](https://github.com/hyperi-io/scalo-py/commit/f7c4e8ff43eb2b184040bb3add200147440c1c5a))
* **secrets:** drop a byte-order mark from a file: credential ([470eaad](https://github.com/hyperi-io/scalo-py/commit/470eaad496cfa5e563adef42fc996851ce9692f8))

## [2.32.16](https://github.com/hyperi-io/scalo-py/compare/v2.32.15...v2.32.16) (2026-12-02)

### Bug Fixes

* **ci:** sync copies to latest scalo-rs release ([60b258c](https://github.com/hyperi-io/scalo-py/commit/60b258cf99ad8778731f03a86327ca73dd5b84fd))
* **cli:** mark a ServiceApp ready when it takes control ([b4b6ad3](https://github.com/hyperi-io/scalo-py/commit/b4b6ad36a359661b8e3cfd447599904c9270bb1a))
* **cli:** read the config file and metrics address as scalo-rs does ([34c26d0](https://github.com/hyperi-io/scalo-py/commit/34c26d0eded27afe00044f1f988de854c42a8d5a))
* **cli:** skip merging when a config file is set ([4b3c52f](https://github.com/hyperi-io/scalo-py/commit/4b3c52f99e4c5fa293c55c771fe14ed653a023e1))
* **cli:** write artefacts where scalo-rs writes them ([249f050](https://github.com/hyperi-io/scalo-py/commit/249f0504fadf30afddd8ce77719ce23a3779be1a))
* **config:** find config files after the .env load ([d3d1e5a](https://github.com/hyperi-io/scalo-py/commit/d3d1e5a60ce506fa7c464920c795804ab0975ce1))
* **config:** map env vars to config keys and read them raw ([09e1918](https://github.com/hyperi-io/scalo-py/commit/09e19189e54b8b3e0e577deb37f0c9e244e4dffb)), closes [#222](https://github.com/hyperi-io/scalo-py/issues/222)
* **config:** match scalo-rs config names ([cfb0d93](https://github.com/hyperi-io/scalo-py/commit/cfb0d9396c485e0f80b44b8da7df9da138fc04c5))
* **config:** reload only when a watched config file changes ([f8b8683](https://github.com/hyperi-io/scalo-py/commit/f8b868314de91173e0b581b2a0d02e06620e051c))
* **config:** replace lists across cascade layers ([f4a4b7d](https://github.com/hyperi-io/scalo-py/commit/f4a4b7da76b6b73a509e56f8f996c82c3356ed7b))
* **config:** type env values as scalo-rs does ([9f9505c](https://github.com/hyperi-io/scalo-py/commit/9f9505c4bd1921693b64ef5c345b4e45d93dce52))
* **deployment:** accept resolute and memory blocks ([b90c7f4](https://github.com/hyperi-io/scalo-py/commit/b90c7f41ebca522f207d335a83b630758cecec67)), closes [#223](https://github.com/hyperi-io/scalo-py/issues/223)
* **deployment:** add install_env to AptRepoContract ([37e5783](https://github.com/hyperi-io/scalo-py/commit/37e5783418ed22804a9115b63e7d4f4f5e96fd7e))
* **deployment:** detect the contract commit as scalo-rs does ([5d8d0f1](https://github.com/hyperi-io/scalo-py/commit/5d8d0f1c4e862a3cbef4c170e47d0f6eda55e093))
* **deps:** allow grippo 0.2 ([8662b21](https://github.com/hyperi-io/scalo-py/commit/8662b21e1d3d44a4c36eb3203bd68eca396e588d))
* **deps:** pin scalo-rs 160dd62 test files ([31daff6](https://github.com/hyperi-io/scalo-py/commit/31daff693ad5aca3b5281753c29ae7044c4fa3ff))
* **deps:** pin scalo-rs 2.14.57 test files ([0d8aa74](https://github.com/hyperi-io/scalo-py/commit/0d8aa742304f1cb69c996a3f541d8babe99b2d5f))
* **deps:** pin scalo-rs 2.14.58 test files ([7130ded](https://github.com/hyperi-io/scalo-py/commit/7130ded59c2d54e20c640d6ab94fd671bd3a0e19))
* **deps:** pin scalo-rs 2.14.59 test files ([fa09ed6](https://github.com/hyperi-io/scalo-py/commit/fa09ed62068d436246f8054b6b79f353f6c01bf2))
* **deps:** pin scalo-rs 2.14.60 test files ([a238db9](https://github.com/hyperi-io/scalo-py/commit/a238db988cae495fd84c0f53f5692fae11e3fca1))
* **deps:** pin scalo-rs 2.14.61 test files ([ab1670a](https://github.com/hyperi-io/scalo-py/commit/ab1670ae4a686cb3a47f70f952af629fac5df27f))
* **deps:** pin scalo-rs 2.14.62 test files ([0c92a59](https://github.com/hyperi-io/scalo-py/commit/0c92a5986a853453b804fdf8bca2f123d1ae19d6))
* **deps:** update clickhouse/clickhouse-server Docker tag to v26.3.71.3 ([6746662](https://github.com/hyperi-io/scalo-py/commit/6746662450244913374abe63f5a304e98eeec626))
* **deps:** update openbao/openbao Docker tag to v2.7.3 ([1ef88b9](https://github.com/hyperi-io/scalo-py/commit/1ef88b9422ae03d90fd0b581604ea28b7c1212b2))
* **deps:** use grippo 0.2.2 ([cc3a07d](https://github.com/hyperi-io/scalo-py/commit/cc3a07d8dc74af516689c0a2908df3a192c72975))
* **expression:** evaluate CEL bool() ([8e9b4dc](https://github.com/hyperi-io/scalo-py/commit/8e9b4dc8975711d2228a47db593285db95bef669)), closes [#182](https://github.com/hyperi-io/scalo-py/issues/182)
* **expression:** read unknown CEL names from a JSON column ([e2d490b](https://github.com/hyperi-io/scalo-py/commit/e2d490b0c9b19f5e67d27a3ed6765020b1fbf486))
* **grippo:** re-export grippo as scalo.grippo ([25a1dc2](https://github.com/hyperi-io/scalo-py/commit/25a1dc2e7545481e3556f571537418fc83eb2af7))
* **health:** log why health checks fail ([8e28d54](https://github.com/hyperi-io/scalo-py/commit/8e28d54cc2c56a18a16b2ced087f88746922fe53)), closes [#162](https://github.com/hyperi-io/scalo-py/issues/162)
* **health:** match scalo-rs probe responses ([f154a3c](https://github.com/hyperi-io/scalo-py/commit/f154a3c46b1eff8a0d1882681106e4532b0918e7))
* **http:** default the HTTP clients to the strong TLS profile ([8526952](https://github.com/hyperi-io/scalo-py/commit/8526952bed9a0f52a386540018da28f50bbb768a))
* **http:** retry and set Kafka defaults as scalo-rs does ([a5098eb](https://github.com/hyperi-io/scalo-py/commit/a5098eb3e4bec597951074f00786fde5dee44cf2))
* **kafka:** write consumer group metric series ([5b43823](https://github.com/hyperi-io/scalo-py/commit/5b43823a642c36d0a154e4bd1c57bfdbd7792fe1))
* **logger:** print scalo-rs's JSON log line ([e69cdb9](https://github.com/hyperi-io/scalo-py/commit/e69cdb9affbea980cb720b1f9628061809b9d9bb))
* **logger:** read log levels, version and bools as scalo-rs does ([57c3f1a](https://github.com/hyperi-io/scalo-py/commit/57c3f1a014b6df3c87917fd791110a1925353b12))
* **logger:** throttle with scalo-rs's token bucket ([00657ca](https://github.com/hyperi-io/scalo-py/commit/00657ca65e3ac535343b9c611ea4c10aa0427311))
* **logger:** withhold a record when grippo panics ([ff667e3](https://github.com/hyperi-io/scalo-py/commit/ff667e3c7ead86fdf72d1dd708d2eb1efd6ad506))
* **logger:** write text log timestamps in UTC ([50f1e61](https://github.com/hyperi-io/scalo-py/commit/50f1e61dc6b0c8380e2fdcbcb0e9c80defd552ca))
* **metrics:** label consumer and info series as scalo-rs does ([900208f](https://github.com/hyperi-io/scalo-py/commit/900208fe68e2aa2ed511f9ef015d4a42328d7d93))
* **metrics:** read the backend and namespace from the adopted settings ([3887b30](https://github.com/hyperi-io/scalo-py/commit/3887b30d30d62a4f9c1a4a9a12c2f3c87fc94ace))
* **perf:** load scalo's modules on first use ([4375ad6](https://github.com/hyperi-io/scalo-py/commit/4375ad64a62bf1a4a16a62b3a19d27c0f8824fc6)), closes [#168](https://github.com/hyperi-io/scalo-py/issues/168)
* **resilience:** count breaker failures inside a time window ([f54c000](https://github.com/hyperi-io/scalo-py/commit/f54c0007af9058c22042db9c81c09db9f5aef8bb)), closes [#213](https://github.com/hyperi-io/scalo-py/issues/213)
* **rules:** match scalo-rs has() on missing parents ([70932eb](https://github.com/hyperi-io/scalo-py/commit/70932ebb6bbf1b7be7bfc8c02f2d14851c95e997))
* **rules:** read numbers as scalo-rs prints them ([b3a90bc](https://github.com/hyperi-io/scalo-py/commit/b3a90bcaa3d43ec9991447dfb54e427903ba7315))
* **scaling:** default the memory gate to 0.8 ([101b7fc](https://github.com/hyperi-io/scalo-py/commit/101b7fc3402604d28fcbc316755f69927e2791b9))
* **secrets:** align secrets and TLS with scalo-rs ([7a533a0](https://github.com/hyperi-io/scalo-py/commit/7a533a0db1cfc18b21c5631b31e52f17ecd98189))
* **secrets:** count cache hits, misses and fetches ([eefe4ee](https://github.com/hyperi-io/scalo-py/commit/eefe4eeef441cedbc74ec6976edc464379e63362))
* **secrets:** serve stale on expired or revoked OpenBao tokens ([c5bc94e](https://github.com/hyperi-io/scalo-py/commit/c5bc94ea04153c56469d1d29a1fd93d7c7ad4223))
* **secrets:** use scalo-rs's cache directory and counters ([680f476](https://github.com/hyperi-io/scalo-py/commit/680f476f6b257968ac46c9fd2745ac17c3d69022))
* **test:** check stale secret handling against scalo-rs ([2936fcd](https://github.com/hyperi-io/scalo-py/commit/2936fcd72f829105fd3bde03efb02abcf76ac9a7))
* **test:** copy in the hyperi-ai and grippo scrub corpora ([0587b9a](https://github.com/hyperi-io/scalo-py/commit/0587b9a03ac7148e160877dc3a7c273b9091524a))
* **test:** open a secrets cache entry scalo-rs sealed ([7951380](https://github.com/hyperi-io/scalo-py/commit/79513806fa867d4c649e0737c0f7c8d9ad8df47c)), closes [#714](https://github.com/hyperi-io/scalo-py/issues/714)
* **version-check:** send scalo-rs's os and arch names ([b295a68](https://github.com/hyperi-io/scalo-py/commit/b295a68f0246c4fc7fba9e535cdb39a5b5cf89aa))

## [2.32.15](https://github.com/hyperi-io/scalo-py/compare/v2.32.14...v2.32.15) (2026-11-30)

### Bug Fixes

* **deployment:** add FieldSpec.suggested_values ([d80b8b4](https://github.com/hyperi-io/scalo-py/commit/d80b8b4eebd071926847b3491c70bc58bd165548))
* **docs:** set the house diagram frontmatter ([610a78b](https://github.com/hyperi-io/scalo-py/commit/610a78b58435756161e7911ed62d3a6d7039eb59))
* **logger:** drop the detect-secrets scrub path ([2aa8fad](https://github.com/hyperi-io/scalo-py/commit/2aa8fad76bf92d5cdcd5c639a9bb4ad1af1ce4ce))
* **logger:** use grippo 0.1.1 for scrubbing ([592275d](https://github.com/hyperi-io/scalo-py/commit/592275dceeac5c55e8547436cc4724ef2a5f842b))

## [2.32.14](https://github.com/hyperi-io/scalo-py/compare/v2.32.13...v2.32.14) (2026-11-27)

### Bug Fixes

* harden logging, secrets, MCP and CLI output ([c894cfd](https://github.com/hyperi-io/scalo-py/commit/c894cfd3a577593a127b383a4c571818171c2258))
* **tests:** build the openssl_conf case contract with model_validate ([5cd52f2](https://github.com/hyperi-io/scalo-py/commit/5cd52f287030220f7631001ac206b505a984bd10))

## [2.32.13](https://github.com/hyperi-io/scalo-py/compare/v2.32.12...v2.32.13) (2026-11-26)

### Bug Fixes

* **deployment:** link each catalogue field to its schema option ([bd9583c](https://github.com/hyperi-io/scalo-py/commit/bd9583cb461136396209c863018dd4c55d9464a4))

## [2.32.12](https://github.com/hyperi-io/scalo-py/compare/v2.32.11...v2.32.12) (2026-11-26)

### Bug Fixes

* **scrub:** mask more credential names and keys ([1750e49](https://github.com/hyperi-io/scalo-py/commit/1750e4941e30ab3fa43282b9fb3c754eaa160c6d))
* **tools:** copy in grippo's narrowing fixture ([7fafb27](https://github.com/hyperi-io/scalo-py/commit/7fafb27538ba5eaee764e41d4266c34d4c7b1190))

## [2.32.11](https://github.com/hyperi-io/scalo-py/compare/v2.32.10...v2.32.11) (2026-11-26)

### Bug Fixes

* **config:** read an opt-in managed config layer ([ddc87e5](https://github.com/hyperi-io/scalo-py/commit/ddc87e54235441263f9b9ec729a38b7d23033fca))
* **deps:** update clickhouse/clickhouse-server Docker tag to v26.3.64.3 ([#211](https://github.com/hyperi-io/scalo-py/issues/211)) ([bc61251](https://github.com/hyperi-io/scalo-py/commit/bc61251546d4f532e461d1bdfb9d669aebfe1903))
* **scrub:** hash labels with HMAC-SHA256, 16 hex ([d90018b](https://github.com/hyperi-io/scalo-py/commit/d90018b26d698192c07d5264fc293d8971e08992))
* **scrub:** honour gitleaks entropy and allowlists ([#215](https://github.com/hyperi-io/scalo-py/issues/215)) ([ea3d0a8](https://github.com/hyperi-io/scalo-py/commit/ea3d0a887ea59ffb86416442f9590573cd1141eb))
* **scrub:** match grippo's card and credential rules ([e8c3b76](https://github.com/hyperi-io/scalo-py/commit/e8c3b76e5d078adb22586b4554b6a0482767bff6))

## [2.32.10](https://github.com/hyperi-io/scalo-py/compare/v2.32.9...v2.32.10) (2026-11-21)

### Bug Fixes

* **config:** protect the DirectoryConfigStore cache ([85e64d5](https://github.com/hyperi-io/scalo-py/commit/85e64d50af54e73193a850072d1e087bb29e726e))
* **config:** use app prefix and --config file ([aa96bb5](https://github.com/hyperi-io/scalo-py/commit/aa96bb53604240495bdd5116b57deba93c77ba5a))
* **deployment:** use libgit2 packages by release ([c45747a](https://github.com/hyperi-io/scalo-py/commit/c45747ace1e01267d344d010ca82142825e16a22))
* **docs:** correct docstrings and drop a commented-out block ([0e28df9](https://github.com/hyperi-io/scalo-py/commit/0e28df98e36528378c8bd26905360c938586703c))
* **logger:** apply ServiceApp logging.scrub ([0a2a431](https://github.com/hyperi-io/scalo-py/commit/0a2a43127f3698ac321c4a49071196d983e807e6))
* **test-support:** retry the Docker daemon probe ([a9336f0](https://github.com/hyperi-io/scalo-py/commit/a9336f0f9fa297fc04760e8804916d2ff1de92dc))
* **tests:** use a fake clock in log throttle tests ([cbb752d](https://github.com/hyperi-io/scalo-py/commit/cbb752d09e06167be4621909cc3f7a5f2d207111))

## [2.32.9](https://github.com/hyperi-io/scalo-py/compare/v2.32.8...v2.32.9) (2026-11-17)

### Bug Fixes

* **config:** import scalo on Windows ([3f89a85](https://github.com/hyperi-io/scalo-py/commit/3f89a8572d989d5c721b4e14e75d3e9625779424))
* **deployment:** read the test image mirror env var live ([8b5834d](https://github.com/hyperi-io/scalo-py/commit/8b5834db68d2fa1ea918d60c422a9e718bed7a27))

## [2.32.8](https://github.com/hyperi-io/scalo-py/compare/v2.32.7...v2.32.8) (2026-11-17)

### Bug Fixes

* **deps:** take opentelemetry-api 1.45.2 for CVE-2026-126360 ([a0fb403](https://github.com/hyperi-io/scalo-py/commit/a0fb40319505a726422b75785555a85a9300a39d))
* **deps:** update clickhouse/clickhouse-server Docker tag to v26.3.62.3 ([3d3ea0a](https://github.com/hyperi-io/scalo-py/commit/3d3ea0a0bff29138a82593e72e72cd857ec44ef3))
* **deps:** update openbao/openbao Docker tag to v2.7.2 ([654e63d](https://github.com/hyperi-io/scalo-py/commit/654e63d7f3c41b246628c56f60afe8150f74f094))
* **mcp:** key preview tokens with a server secret ([#196](https://github.com/hyperi-io/scalo-py/issues/196)) ([0d2c7b5](https://github.com/hyperi-io/scalo-py/commit/0d2c7b5d8d8f9ee8048cc6973d2dee434048180c))
* **test-support:** pull Docker Hub test images through GHCR mirror ([#197](https://github.com/hyperi-io/scalo-py/issues/197)) ([d13ab31](https://github.com/hyperi-io/scalo-py/commit/d13ab31c8ad25e1610dea8cef25bcf4b84cc0a72))
* **types:** clear the diagnostics ty 0.0.95 raises ([#188](https://github.com/hyperi-io/scalo-py/issues/188)) ([335ac35](https://github.com/hyperi-io/scalo-py/commit/335ac3512a7faae42fcb38231af4a40116dd7889))

## [2.32.7](https://github.com/hyperi-io/scalo-py/compare/v2.32.6...v2.32.7) (2026-11-11)

### Bug Fixes

* **kafka:** add strimzi-no-tls and redpanda-no-tls providers ([08cfd08](https://github.com/hyperi-io/scalo-py/commit/08cfd08b0fad5a588aff862a5c404851984f475e))

## [2.32.6](https://github.com/hyperi-io/scalo-py/compare/v2.32.5...v2.32.6) (2026-11-11)

### Bug Fixes

* **ci:** name the licences the checker cannot map ([75f5e37](https://github.com/hyperi-io/scalo-py/commit/75f5e3739f9767f63c8494d69828d498881667c5))
* **expression:** type JSON paths in pushed-down CEL filters ([1f19b11](https://github.com/hyperi-io/scalo-py/commit/1f19b1103564a7552df821365f44c5ef0141abc2))
* **secrets:** remove the Ansible Vault provider ([abeff6c](https://github.com/hyperi-io/scalo-py/commit/abeff6c80b545f01eacb474b3f3815614ee32fe1))

## [2.32.5](https://github.com/hyperi-io/scalo-py/compare/v2.32.4...v2.32.5) (2026-11-04)

### Bug Fixes

* **api:** align lists, errors, preconditions and operations ([#176](https://github.com/hyperi-io/scalo-py/issues/176)) ([d7c77da](https://github.com/hyperi-io/scalo-py/commit/d7c77dad1d33db72ec52b65d188ab998700cf369))

## [2.32.4](https://github.com/hyperi-io/scalo-py/compare/v2.32.3...v2.32.4) (2026-11-01)

### Bug Fixes

* let the full tier run the startup smoke tests and allow the GCP credential skip ([#175](https://github.com/hyperi-io/scalo-py/issues/175)) ([fe952ef](https://github.com/hyperi-io/scalo-py/commit/fe952eff2dd601c38babb6ee11610149aceb3412))
* manual remediation of LLM auto fixes -- bound Kafka calls, fix review findings ([#174](https://github.com/hyperi-io/scalo-py/issues/174)) ([3f2a2c5](https://github.com/hyperi-io/scalo-py/commit/3f2a2c542fe01148e3b8251b59dc0bc2f27f94b6))

## [2.32.3](https://github.com/hyperi-io/scalo-py/compare/v2.32.2...v2.32.3) (2026-10-31)

### Bug Fixes

* build the default scrubber without compiling its secret rules ([#167](https://github.com/hyperi-io/scalo-py/issues/167)) ([919bf37](https://github.com/hyperi-io/scalo-py/commit/919bf37215faa02c02fd26d90066c6fd42ef5c9c)), closes [#69](https://github.com/hyperi-io/scalo-py/issues/69)
* hold the scrubber in flight to test a cancelled health check ([#169](https://github.com/hyperi-io/scalo-py/issues/169)) ([9497388](https://github.com/hyperi-io/scalo-py/commit/949738815fe38549a8e1d85e35db451ffefe1172)), closes [#167](https://github.com/hyperi-io/scalo-py/issues/167)
* keep test log lines out of the CI annotations ([#165](https://github.com/hyperi-io/scalo-py/issues/165)) ([4580cca](https://github.com/hyperi-io/scalo-py/commit/4580ccab5ebd209c57cee349a7c9c340f3eebcab))
* per-signal OTLP env vars, pod identity, scaling gauge tick and OTel metrics follow-ups ([#166](https://github.com/hyperi-io/scalo-py/issues/166)) ([5e951b3](https://github.com/hyperi-io/scalo-py/commit/5e951b3ca156c184c934148c4cd439c293a18989))
* refuse a missing --config, write config atomically, bind IPv6, never retry POST or PATCH ([#170](https://github.com/hyperi-io/scalo-py/issues/170)) ([1d698cd](https://github.com/hyperi-io/scalo-py/commit/1d698cd9809841bf9978bfdacac607ad09fffb2b))
* run the test suite in parallel ([#164](https://github.com/hyperi-io/scalo-py/issues/164)) ([f7c190e](https://github.com/hyperi-io/scalo-py/commit/f7c190e7676d50d9851011481c6e533fa875fa68))
* stop the scrubber build paying for a noop metrics sink and an unused phone library ([#163](https://github.com/hyperi-io/scalo-py/issues/163)) ([7832817](https://github.com/hyperi-io/scalo-py/commit/7832817fe4e95fef2410242cb8768edaa2a26c79))

## [2.32.2](https://github.com/hyperi-io/scalo-py/compare/v2.32.1...v2.32.2) (2026-10-25)

### Bug Fixes

* redact only the gitleaks secret, so a scrubbed JSON line still parses ([#161](https://github.com/hyperi-io/scalo-py/issues/161)) ([1c1f32c](https://github.com/hyperi-io/scalo-py/commit/1c1f32caa96735166ff618c666e443fea261b9a3))
* **security:** re-vendor the deployment contract schema and update virtualenv ([#158](https://github.com/hyperi-io/scalo-py/issues/158)) ([77eb78b](https://github.com/hyperi-io/scalo-py/commit/77eb78ba43db83aeeecee11443eea31cdb9a1ccc))

## [2.32.1](https://github.com/hyperi-io/scalo-py/compare/v2.32.0...v2.32.1) (2026-10-24)

### Bug Fixes

* name the identity fixture's real inputs in IDENTITY.md ([#156](https://github.com/hyperi-io/scalo-py/issues/156)) ([14c49f1](https://github.com/hyperi-io/scalo-py/commit/14c49f1958076d8f0f7ce79c47e23a14f06fdfa3))
* **secrets:** health checks say why, providers load when used ([#153](https://github.com/hyperi-io/scalo-py/issues/153)) ([39694b4](https://github.com/hyperi-io/scalo-py/commit/39694b44836c67c92528e3029dcb529641339001))
* **security:** update filelock to 4.2.1 for CVE-2026-112940 ([#157](https://github.com/hyperi-io/scalo-py/issues/157)) ([7302b7a](https://github.com/hyperi-io/scalo-py/commit/7302b7abf3c88afe77f0ed9e461e669b8101c67e))

## [2.32.0](https://github.com/hyperi-io/scalo-py/compare/v2.31.21...v2.32.0) (2026-10-22)

### Features

* **mcp:** serve CLI and MCP tools from one OpenAPI spec ([#148](https://github.com/hyperi-io/scalo-py/issues/148)) ([db05ad8](https://github.com/hyperi-io/scalo-py/commit/db05ad82022a422602ee9a8ffbf7462a7e75dd4b))

### Bug Fixes

* **cli:** build a CLI from an OpenAPI spec alone ([#147](https://github.com/hyperi-io/scalo-py/issues/147)) ([02f1690](https://github.com/hyperi-io/scalo-py/commit/02f1690e74a030d226574f0fc68db3a6756f011e))
* **config:** parse YAML with libyaml when available ([54b37b5](https://github.com/hyperi-io/scalo-py/commit/54b37b54d54c6f0dcd90dff3ec06645845b478dc))
* **secrets:** add a kubernetes secrets provider ([#150](https://github.com/hyperi-io/scalo-py/issues/150)) ([9144bad](https://github.com/hyperi-io/scalo-py/commit/9144bad74bc5154e20a913c62e04e96a44b26ea7))
* **security:** update opentelemetry to 1.45.1 for CVE-2026-114603 ([#154](https://github.com/hyperi-io/scalo-py/issues/154)) ([1a47cc2](https://github.com/hyperi-io/scalo-py/commit/1a47cc297ea50b4c57bc80137e0e74bc2f5acbfb))
* **security:** update virtualenv to 21.14.10 for three advisories ([#149](https://github.com/hyperi-io/scalo-py/issues/149)) ([d9b5a6f](https://github.com/hyperi-io/scalo-py/commit/d9b5a6fd8a687ac9ce42a968fa94010df45e42fb))

## [2.31.21](https://github.com/hyperi-io/scalo-py/compare/v2.31.20...v2.31.21) (2026-10-21)

### Bug Fixes

* **expression:** treat existsOne as the iteration macro it is ([#145](https://github.com/hyperi-io/scalo-py/issues/145)) ([4691dd0](https://github.com/hyperi-io/scalo-py/commit/4691dd07b8a431b97ad622a8e3eae1ba91ca76ec))

## [2.31.20](https://github.com/hyperi-io/scalo-py/compare/v2.31.19...v2.31.20) (2026-10-20)

### Bug Fixes

* **expression:** add the rule set engine ([#143](https://github.com/hyperi-io/scalo-py/issues/143)) ([3dfc85d](https://github.com/hyperi-io/scalo-py/commit/3dfc85da4e0923c52f11b6218600e16618f3f6ba))
* **tests:** assert gather_with_timeouts runs its tasks together, not how fast ([#144](https://github.com/hyperi-io/scalo-py/issues/144)) ([096fb09](https://github.com/hyperi-io/scalo-py/commit/096fb0947e1581093ee9d703b31f74ad1a0558f9))

## [2.31.19](https://github.com/hyperi-io/scalo-py/compare/v2.31.18...v2.31.19) (2026-10-20)

### Bug Fixes

* **api:** add scalo.api FastAPI conventions ([#140](https://github.com/hyperi-io/scalo-py/issues/140)) ([e57d633](https://github.com/hyperi-io/scalo-py/commit/e57d6334fa02ff59bfb0a825091fa3c1c00e0194))
* **deployment:** accept the contract hot_paths field ([#141](https://github.com/hyperi-io/scalo-py/issues/141)) ([3a511c8](https://github.com/hyperi-io/scalo-py/commit/3a511c87670e91c3ac34e219b9a4c6cb8411c45f))
* **security:** update certifi to 2026.10.19 for GHSA-6q48-6c7w-9gw2 ([#142](https://github.com/hyperi-io/scalo-py/issues/142)) ([471bea8](https://github.com/hyperi-io/scalo-py/commit/471bea8374448afae8799bad2a263c8fb3cf2932))

## [2.31.18](https://github.com/hyperi-io/scalo-py/compare/v2.31.17...v2.31.18) (2026-10-18)

### Bug Fixes

* clear the ty and docstring warn tiers ([#138](https://github.com/hyperi-io/scalo-py/issues/138)) ([9981876](https://github.com/hyperi-io/scalo-py/commit/9981876da91795b38ef53276e5ec91d844005863))
* label HTTP metrics by full route template, count each replica once ([#137](https://github.com/hyperi-io/scalo-py/issues/137)) ([982e348](https://github.com/hyperi-io/scalo-py/commit/982e34896b5f90e279f5e437cf01ab527a5eb9b5))
* **tests:** keep the deliberate reload failure out of the CI annotations ([#139](https://github.com/hyperi-io/scalo-py/issues/139)) ([9803479](https://github.com/hyperi-io/scalo-py/commit/980347989e2d1500ac987048824319310ba789c8))

## [2.31.17](https://github.com/hyperi-io/scalo-py/compare/v2.31.16...v2.31.17) (2026-10-17)

### Bug Fixes

* **security:** mask scheme values and key:: ([#134](https://github.com/hyperi-io/scalo-py/issues/134)) ([5e33eb6](https://github.com/hyperi-io/scalo-py/commit/5e33eb6ebd36e6b46a37f4382810490d85d9a572))

## [2.31.16](https://github.com/hyperi-io/scalo-py/compare/v2.31.15...v2.31.16) (2026-10-17)

### Bug Fixes

* **security:** mask whole Authorization values ([#133](https://github.com/hyperi-io/scalo-py/issues/133)) ([959f288](https://github.com/hyperi-io/scalo-py/commit/959f288095f1368a634afc6198f26f7f23c64780))
* **security:** never retry LocalProtocolError ([#132](https://github.com/hyperi-io/scalo-py/issues/132)) ([dd0afe9](https://github.com/hyperi-io/scalo-py/commit/dd0afe92b0d77540121b7a68a1a55985490bdd97))

## [2.31.15](https://github.com/hyperi-io/scalo-py/compare/v2.31.14...v2.31.15) (2026-10-15)

### Bug Fixes

* **secrets:** skip a provider whose SDK is missing ([#131](https://github.com/hyperi-io/scalo-py/issues/131)) ([94c16ce](https://github.com/hyperi-io/scalo-py/commit/94c16ce50ac950b679ad51d2e0c123991027cb04))

## [2.31.14](https://github.com/hyperi-io/scalo-py/compare/v2.31.13...v2.31.14) (2026-10-15)

### Bug Fixes

* **secrets:** customer KMS key, delete window, no default region, 0600 files ([#130](https://github.com/hyperi-io/scalo-py/issues/130)) ([de3d41e](https://github.com/hyperi-io/scalo-py/commit/de3d41ec8ea2c58d67d55a3b2396719cdb2f0fb3))

## [2.31.13](https://github.com/hyperi-io/scalo-py/compare/v2.31.12...v2.31.13) (2026-10-14)

### Bug Fixes

* mask credential values that never close ([#129](https://github.com/hyperi-io/scalo-py/issues/129)) ([7197840](https://github.com/hyperi-io/scalo-py/commit/71978400ef0ea34ff0f85f7587b427d258449efb))
* mask Name(...) values, vendor masking corpus ([#128](https://github.com/hyperi-io/scalo-py/issues/128)) ([b833423](https://github.com/hyperi-io/scalo-py/commit/b833423524c4f3a6ab7e9323d6a9bd2254141463))
* mask quoted values past escaped quotes ([#127](https://github.com/hyperi-io/scalo-py/issues/127)) ([c82849b](https://github.com/hyperi-io/scalo-py/commit/c82849bab918fa0aa2bd2844100175de6e5d99ac))

## [2.31.12](https://github.com/hyperi-io/scalo-py/compare/v2.31.11...v2.31.12) (2026-10-14)

### Bug Fixes

* mask whole URL passwords, narrow pair rule ([#125](https://github.com/hyperi-io/scalo-py/issues/125)) ([6c87c43](https://github.com/hyperi-io/scalo-py/commit/6c87c432f1e9dd0a31fd0a5651e684a6a8813f42)), closes [#124](https://github.com/hyperi-io/scalo-py/issues/124)

## [2.31.11](https://github.com/hyperi-io/scalo-py/compare/v2.31.10...v2.31.11) (2026-10-14)

### Bug Fixes

* one substring matcher for credential names ([#123](https://github.com/hyperi-io/scalo-py/issues/123)) ([b7f1e40](https://github.com/hyperi-io/scalo-py/commit/b7f1e40f5618982bc35bc53fac26023c0923025b)), closes [#51](https://github.com/hyperi-io/scalo-py/issues/51)

## [2.31.10](https://github.com/hyperi-io/scalo-py/compare/v2.31.9...v2.31.10) (2026-10-13)

### Bug Fixes

* take each OTel meter from its own provider, and correct METRICS.md ([#119](https://github.com/hyperi-io/scalo-py/issues/119)) ([dc62806](https://github.com/hyperi-io/scalo-py/commit/dc62806d6544c5186bf6ad79cb9e434c31d2695b))

## [2.31.9](https://github.com/hyperi-io/scalo-py/compare/v2.31.8...v2.31.9) (2026-10-13)

### Bug Fixes

* break the config debug-log import cycle ([#117](https://github.com/hyperi-io/scalo-py/issues/117)) ([549ca72](https://github.com/hyperi-io/scalo-py/commit/549ca72f6d84699304ca81b689ca9e6dd9246045)), closes [#116](https://github.com/hyperi-io/scalo-py/issues/116)
* stop importing scalo.config from loading .env into os.environ ([#116](https://github.com/hyperi-io/scalo-py/issues/116)) ([b01cfeb](https://github.com/hyperi-io/scalo-py/commit/b01cfeb705b4019354cc96a905b50c608df576ba)), closes [#115](https://github.com/hyperi-io/scalo-py/issues/115)

## [2.31.8](https://github.com/hyperi-io/scalo-py/compare/v2.31.7...v2.31.8) (2026-10-11)

### Bug Fixes

* flush buffered spans on exit within the 2s bound ([#113](https://github.com/hyperi-io/scalo-py/issues/113)) ([eac4dcb](https://github.com/hyperi-io/scalo-py/commit/eac4dcb739b628e70c6796f464a11d0355301c11))
* prove span export protocol, document FastAPI ([#111](https://github.com/hyperi-io/scalo-py/issues/111)) ([1f8b015](https://github.com/hyperi-io/scalo-py/commit/1f8b015d83c1e78ec8732445593145b33d3b530b)), closes [#79](https://github.com/hyperi-io/scalo-py/issues/79)

## [2.31.7](https://github.com/hyperi-io/scalo-py/compare/v2.31.6...v2.31.7) (2026-10-11)

### Bug Fixes

* clear vulture's real findings and check against Python 3.14 ([#108](https://github.com/hyperi-io/scalo-py/issues/108)) ([6f08c1f](https://github.com/hyperi-io/scalo-py/commit/6f08c1fba93d6c4f4a55a877096d94b4037f18ff))
* publish the current one-line description ([#110](https://github.com/hyperi-io/scalo-py/issues/110)) ([a2ca67b](https://github.com/hyperi-io/scalo-py/commit/a2ca67b58f7ea41bc8bf1f54c045c77e5e87fed0))

## [2.31.6](https://github.com/hyperi-io/scalo-py/compare/v2.31.5...v2.31.6) (2026-10-11)

### Bug Fixes

* retire the chart and argocd generators ([#104](https://github.com/hyperi-io/scalo-py/issues/104)) ([f18eee5](https://github.com/hyperi-io/scalo-py/commit/f18eee5ce031cc25b8051cadf887e57489236237))

## [2.31.5](https://github.com/hyperi-io/scalo-py/compare/v2.31.4...v2.31.5) (2026-10-11)

### Bug Fixes

* keep the socket error under a retried http error ([#103](https://github.com/hyperi-io/scalo-py/issues/103)) ([4fbfcd7](https://github.com/hyperi-io/scalo-py/commit/4fbfcd7cf5e132e5adad2dc1ccd9fb8358e4c815))

## [2.31.4](https://github.com/hyperi-io/scalo-py/compare/v2.31.3...v2.31.4) (2026-10-11)

### Bug Fixes

* count the first call in ReconnectingResilience's attempts ([#93](https://github.com/hyperi-io/scalo-py/issues/93)) ([54730be](https://github.com/hyperi-io/scalo-py/commit/54730be8a1e5f56d2454a5e549ce066182805a81))
* parse the contract's service_account field ([#95](https://github.com/hyperi-io/scalo-py/issues/95)) ([fe8dd20](https://github.com/hyperi-io/scalo-py/commit/fe8dd205c4ca93f1892318b9ca97a88352f5bfeb)), closes [hyperi-io/scalo-rs#317](https://github.com/hyperi-io/scalo-rs/issues/317)
* redact percent-encoded emails in log scrub ([#98](https://github.com/hyperi-io/scalo-py/issues/98)) ([e54fed4](https://github.com/hyperi-io/scalo-py/commit/e54fed4153073314e991319836a18898a9703e9d))
* secrets cache, rotation and email scrub ([#99](https://github.com/hyperi-io/scalo-py/issues/99)) ([4e008e1](https://github.com/hyperi-io/scalo-py/commit/4e008e1203fbb203cd1e90982b18205bf78ce64c))
* skip the GCP tests on an unusable login and clear two test warnings ([#94](https://github.com/hyperi-io/scalo-py/issues/94)) ([185ad77](https://github.com/hyperi-io/scalo-py/commit/185ad779745dace3a042cda180306352aa0f6aa9))

## [2.31.3](https://github.com/hyperi-io/scalo-py/compare/v2.31.2...v2.31.3) (2026-10-08)

### Bug Fixes

* app name and container detection at import ([#85](https://github.com/hyperi-io/scalo-py/issues/85)) ([8de0dd4](https://github.com/hyperi-io/scalo-py/commit/8de0dd4c628292ec0ac2ae07b76af51f7f6449bb)), closes [#83](https://github.com/hyperi-io/scalo-py/issues/83)
* parse and emit deployment contract schema 4 ([#87](https://github.com/hyperi-io/scalo-py/issues/87)) ([d23f007](https://github.com/hyperi-io/scalo-py/commit/d23f0076650d210c227d70ed497db34f9d5014e9))
* parse scalo-rs contracts, drop x-dfe-secret ([#86](https://github.com/hyperi-io/scalo-py/issues/86)) ([0dee0d7](https://github.com/hyperi-io/scalo-py/commit/0dee0d79405c1433071ff7ebabfcf401bd234864))
* refuse a dial name that is not a Helm value key, and NaN in emitted JSON ([#92](https://github.com/hyperi-io/scalo-py/issues/92)) ([0d8145f](https://github.com/hyperi-io/scalo-py/commit/0d8145f64a5ced9827ec0c972bdf60c08b23bb67))
* refuse the contracts scalo-rs refuses ([#88](https://github.com/hyperi-io/scalo-py/issues/88)) ([7ef5a7c](https://github.com/hyperi-io/scalo-py/commit/7ef5a7cd0d4ed7d6666f6276050646ee0627fc4b))
* remove the unused deployment.topology module ([#91](https://github.com/hyperi-io/scalo-py/issues/91)) ([d63eb5d](https://github.com/hyperi-io/scalo-py/commit/d63eb5da8a152c77c341ef67ba22348fb226f134))
* sync the contract schema to scalo-rs and name size_limit in its own refusal ([#89](https://github.com/hyperi-io/scalo-py/issues/89)) ([8c2826e](https://github.com/hyperi-io/scalo-py/commit/8c2826e7eaf282a0aa73215a34120b53061a54ad))

## [2.31.2](https://github.com/hyperi-io/scalo-py/compare/v2.31.1...v2.31.2) (2026-10-07)

### Bug Fixes

* keep test fixtures out of secret scanning. ([#81](https://github.com/hyperi-io/scalo-py/issues/81)) ([a648a04](https://github.com/hyperi-io/scalo-py/commit/a648a0447468fa0465fa5113db32feaf8dea8a15))
* load only the .env files the config cascade documents ([#84](https://github.com/hyperi-io/scalo-py/issues/84)) ([11d4f4d](https://github.com/hyperi-io/scalo-py/commit/11d4f4dc3827a483c45f6a1094cb8ea7de604dab)), closes [#80](https://github.com/hyperi-io/scalo-py/issues/80)

## [2.31.1](https://github.com/hyperi-io/scalo-py/compare/v2.31.0...v2.31.1) (2026-10-06)

### Bug Fixes

* **deps:** update dependencies for GA ([#76](https://github.com/hyperi-io/scalo-py/issues/76)) ([8012067](https://github.com/hyperi-io/scalo-py/commit/80120672f9bf29f426cc17c88a0d088cdb737d47))

## [2.31.0](https://github.com/hyperi-io/scalo-py/compare/v2.30.7...v2.31.0) (2026-10-05)

### Features

* **contract:** no vendor or product defaults ([#63](https://github.com/hyperi-io/scalo-py/issues/63)) ([cc75b0f](https://github.com/hyperi-io/scalo-py/commit/cc75b0f9f5c4af2119a8786957ae8050df58710e))

### Bug Fixes

* allowlist the masking corpus at its tests/fixtures path ([#75](https://github.com/hyperi-io/scalo-py/issues/75)) ([fc45b2f](https://github.com/hyperi-io/scalo-py/commit/fc45b2f4affea0d031bdd0d6d5f37fe99b045630)), closes [#68](https://github.com/hyperi-io/scalo-py/issues/68)
* bind DDL name, CPU seconds parity, CI notices ([#70](https://github.com/hyperi-io/scalo-py/issues/70)) ([9a13f5b](https://github.com/hyperi-io/scalo-py/commit/9a13f5bb52ae82f0c26e24d811d25db3d2f0dfc3)), closes [#33](https://github.com/hyperi-io/scalo-py/issues/33) [#59](https://github.com/hyperi-io/scalo-py/issues/59) [#15](https://github.com/hyperi-io/scalo-py/issues/15)
* bump pyjwt and virtualenv for pip-audit advisories ([#60](https://github.com/hyperi-io/scalo-py/issues/60)) ([655eae6](https://github.com/hyperi-io/scalo-py/commit/655eae632699220ed4fd01956b7e2cad2873e4a9))
* correct three file headers to Apache-2.0 ([#73](https://github.com/hyperi-io/scalo-py/issues/73)) ([07e6fcf](https://github.com/hyperi-io/scalo-py/commit/07e6fcf948bf98fcaf93d87116ba12e59405e155))
* **deps:** raise dulwich to 1.2.15 for four advisories ([301eee5](https://github.com/hyperi-io/scalo-py/commit/301eee59237bb1728d873cc05844c7fa004d9c6c))
* **docs:** say which logging keys setup() does not read ([2fd8d6f](https://github.com/hyperi-io/scalo-py/commit/2fd8d6f772565af10cc56820c36c6d6c54e1d336))
* **docs:** setup() says which config keys never reach it ([#66](https://github.com/hyperi-io/scalo-py/issues/66)) ([5f6d7bd](https://github.com/hyperi-io/scalo-py/commit/5f6d7bd5266b940aa2fea86993d8eb98aff2a73b))
* drop DFE and HyperI names left in scalo-py ([#67](https://github.com/hyperi-io/scalo-py/issues/67)) ([22ade53](https://github.com/hyperi-io/scalo-py/commit/22ade53363519b30ed90ad6c0b891b829d2d2fed))
* drop DFE-internal references from public docs and comments ([#72](https://github.com/hyperi-io/scalo-py/issues/72)) ([71d1c28](https://github.com/hyperi-io/scalo-py/commit/71d1c283b97ffeaab302d52c7dde48e5ad72bdbc))
* keep the parity test corpora out of the wheel ([#68](https://github.com/hyperi-io/scalo-py/issues/68)) ([9ee02f0](https://github.com/hyperi-io/scalo-py/commit/9ee02f04387874901b817e4d9c21b68d1ed6d11c))
* **logger:** harden the scrub filter ([#62](https://github.com/hyperi-io/scalo-py/issues/62)) ([2384795](https://github.com/hyperi-io/scalo-py/commit/23847959999d1bd7c903e34c33c93341b6f688d7))
* **logger:** render fields and honour auto format ([#61](https://github.com/hyperi-io/scalo-py/issues/61)) ([113f172](https://github.com/hyperi-io/scalo-py/commit/113f172d9cfc7376a928e58e89186b7d923b1430))
* suppress the false alert on AWS batch logging ([#56](https://github.com/hyperi-io/scalo-py/issues/56)) ([cf73c5d](https://github.com/hyperi-io/scalo-py/commit/cf73c5d78cf2bc3303fe3e9d95e63579e361694d)), closes [#23](https://github.com/hyperi-io/scalo-py/issues/23)
* trim the app environment and skip blank values ([#55](https://github.com/hyperi-io/scalo-py/issues/55)) ([ac0ee9b](https://github.com/hyperi-io/scalo-py/commit/ac0ee9ba1ed71c876764c244c9046cf767ccee5f))
* type the deployment import stub as NoReturn ([#71](https://github.com/hyperi-io/scalo-py/issues/71)) ([c428fe9](https://github.com/hyperi-io/scalo-py/commit/c428fe9e3b005b2aa09dc0b5a77aaf63e6e77a60)), closes [#48](https://github.com/hyperi-io/scalo-py/issues/48)

## [2.30.7](https://github.com/hyperi-io/scalo-py/compare/v2.30.6...v2.30.7) (2026-09-30)

### Bug Fixes

* **deps:** require pyjwt 2.14.0 for ten new CVEs ([547369b](https://github.com/hyperi-io/scalo-py/commit/547369b220ee81e7008ffd31755085a0565c64d2))
* **metrics:** export gauges on every collection ([8e1f994](https://github.com/hyperi-io/scalo-py/commit/8e1f99450537b32f4daa2b70e95a2628369dbcd7))
* **metrics:** resource gauges, HTTP server metrics, real buckets ([6380960](https://github.com/hyperi-io/scalo-py/commit/63809601f486967288fc91ef5917ec75e4db2a3f))

## [2.30.5](https://github.com/hyperi-io/scalo-py/compare/v2.30.4...v2.30.5) (2026-09-27)

### Bug Fixes

* clear the charset, sha1 and hadolint warnings ([#49](https://github.com/hyperi-io/scalo-py/issues/49)) ([06d18cc](https://github.com/hyperi-io/scalo-py/commit/06d18cc2a3abd0228d776262e7c9b119dfb98460))
* config-check checks what run will actually do ([#43](https://github.com/hyperi-io/scalo-py/issues/43)) ([8df7d67](https://github.com/hyperi-io/scalo-py/commit/8df7d671df6a2f858227970c3fd6f59af530ea53)), closes [#29](https://github.com/hyperi-io/scalo-py/issues/29) [#24](https://github.com/hyperi-io/scalo-py/issues/24) [#31](https://github.com/hyperi-io/scalo-py/issues/31) [#25](https://github.com/hyperi-io/scalo-py/issues/25)
* **kafka:** default the producer codec to zstd, not lz4 ([#44](https://github.com/hyperi-io/scalo-py/issues/44)) ([42c722e](https://github.com/hyperi-io/scalo-py/commit/42c722e7be560478fc4426833394ee9ddbeacc36))
* **logger:** cap the AWS SDK loggers so DEBUG never logs a secret ([58c1fde](https://github.com/hyperi-io/scalo-py/commit/58c1fdefdcd1b6ba08ffde2fc900f22eea07970e))
* resolve the code-scanning alerts and the AWS batch-fetch KeyError ([#45](https://github.com/hyperi-io/scalo-py/issues/45)) ([efab823](https://github.com/hyperi-io/scalo-py/commit/efab823abc02ceb1ec34ca63074b59216ab95e7e))
* stop the test suite killing other processes, clear semgrep, re-vendor the patterns ([#50](https://github.com/hyperi-io/scalo-py/issues/50)) ([9c8f5d6](https://github.com/hyperi-io/scalo-py/commit/9c8f5d638822509ba4fff61083078d916c83bfdc))

## [2.30.4](https://github.com/hyperi-io/scalo-py/compare/v2.30.3...v2.30.4) (2026-09-24)

### Bug Fixes

* drop Redis from env detection and examples ([136dc16](https://github.com/hyperi-io/scalo-py/commit/136dc16e087c573bef7a28c66fa72af4773e06ef))

## [2.30.3](https://github.com/hyperi-io/scalo-py/compare/v2.30.2...v2.30.3) (2026-09-24)

### Bug Fixes

* **scrub:** mask env-style and TOML keys in L2 ([#40](https://github.com/hyperi-io/scalo-py/issues/40)) ([dd97c60](https://github.com/hyperi-io/scalo-py/commit/dd97c605a5dcab0b1627fec47ac57b9bb40441cc))

## [2.30.2](https://github.com/hyperi-io/scalo-py/compare/v2.30.1...v2.30.2) (2026-09-24)

### Bug Fixes

* **kafka:** derive internal group ids from config ([#39](https://github.com/hyperi-io/scalo-py/issues/39)) ([114717d](https://github.com/hyperi-io/scalo-py/commit/114717d3aee5cea0f2bcf2b81ad8ad45764200b8)), closes [#171](https://github.com/hyperi-io/scalo-py/issues/171)
* **scrub:** exclude one gitleaks rule by id ([#37](https://github.com/hyperi-io/scalo-py/issues/37)) ([be94253](https://github.com/hyperi-io/scalo-py/commit/be9425327d43fc5e22d59242060a93f84db26022)), closes [hyperi-io/hyperi-ci#255](https://github.com/hyperi-io/hyperi-ci/issues/255)

## [2.30.1](https://github.com/hyperi-io/scalo-py/compare/v2.30.0...v2.30.1) (2026-09-23)

### Bug Fixes

* **docs:** add the README Context section and lowercase the architecture doc ([#35](https://github.com/hyperi-io/scalo-py/issues/35)) ([c4fdc8f](https://github.com/hyperi-io/scalo-py/commit/c4fdc8fd341de3cb522e8e060acdcbc17739c3f2)), closes [#28](https://github.com/hyperi-io/scalo-py/issues/28)
* lead with the hero line, and cut the README to it ([#36](https://github.com/hyperi-io/scalo-py/issues/36)) ([e0fa31e](https://github.com/hyperi-io/scalo-py/commit/e0fa31ef65d81f6a8eac0ff3948024eab980d55d))
* raise the Python floor to 3.14 ([0c4c138](https://github.com/hyperi-io/scalo-py/commit/0c4c138effa044ded33f3e27332b6547c3ef2b84))

## [2.30.0](https://github.com/hyperi-io/scalo-py/compare/v2.29.18...v2.30.0) (2026-08-27)

### Features

* version check on by default with app-supplied endpoint defaults ([3f76051](https://github.com/hyperi-io/scalo-py/commit/3f760519c561d68f8610439f83b37f70a69f930c))

## [2.29.18](https://github.com/hyperi-io/scalo-py/compare/v2.29.17...v2.29.18) (2026-08-27)

### Bug Fixes

* platform-derived version-check instance id, shared contract with scalo-rs ([d459b63](https://github.com/hyperi-io/scalo-py/commit/d459b635c654be25889baa6c4a6b76ab82e554a8))

## [2.29.17](https://github.com/hyperi-io/scalo-py/compare/v2.29.16...v2.29.17) (2026-08-26)

### Bug Fixes

* **ddl:** pick the ClickHouse table engine by sensing the server ([#21](https://github.com/hyperi-io/scalo-py/issues/21)) ([17e6597](https://github.com/hyperi-io/scalo-py/commit/17e6597558ead638189af8189b42abb3c294fece))

## [2.29.16](https://github.com/hyperi-io/scalo-py/compare/v2.29.15...v2.29.16) (2026-08-23)

### Bug Fixes

* **logger:** unset log format derives from otel presence ([#19](https://github.com/hyperi-io/scalo-py/issues/19)) ([5e1e6c2](https://github.com/hyperi-io/scalo-py/commit/5e1e6c264e6ca5bcfe138a5136b635052c95eea8)), closes [scalo-rs#38](https://github.com/hyperi-io/scalo-rs/issues/38)

## [2.29.15](https://github.com/hyperi-io/scalo-py/compare/v2.29.14...v2.29.15) (2026-08-22)

### Bug Fixes

* **deps:** bump the pip override to the PYSEC-2026-3721 fix ([2492922](https://github.com/hyperi-io/scalo-py/commit/24929222e123d99edd9ed1fda12d65dfdc854e1d))
* **metrics:** make [metrics] install the default dual-export backend ([5a426c1](https://github.com/hyperi-io/scalo-py/commit/5a426c19aaf7c5fc4ba107e905f7222ce8d2ceb3))

## [2.29.14](https://github.com/hyperi-io/scalo-py/compare/v2.29.13...v2.29.14) (2026-08-18)

### Bug Fixes

* **cli:** load config before the logger, and export OTLP by default ([b61e433](https://github.com/hyperi-io/scalo-py/commit/b61e433c365b452057a3a87ce3f945fd6e7ae759))
* **deployment:** pin the Confluent signing key before the build trusts it ([eee8a71](https://github.com/hyperi-io/scalo-py/commit/eee8a7190cf5c5208a662e99a4b36b74293b3716))
* **docs:** name scalo and scalo-rs, and the env vars that actually exist ([da005a0](https://github.com/hyperi-io/scalo-py/commit/da005a0d430bb742ed8d92508d8609778b1c5d9b)), closes [#7](https://github.com/hyperi-io/scalo-py/issues/7) [#7](https://github.com/hyperi-io/scalo-py/issues/7)
* **repo:** take the security releases, and fix a gitignore that ignored nothing ([1dc0aeb](https://github.com/hyperi-io/scalo-py/commit/1dc0aeb0d84957cfabbbbab723b9ccaf443690c8)), closes [PKCS#7](https://github.com/hyperi-io/PKCS/issues/7)
* **test:** fail the build on a circular import at startup ([b5df93a](https://github.com/hyperi-io/scalo-py/commit/b5df93ae2d7ee986d100c9d724edd70181d9634b))

## [2.29.13](https://github.com/hyperi-io/scalo-py/compare/v2.29.12...v2.29.13) (2026-08-03)

# Changelog

`scalo` continues the version line of `hyperi-pylib`, the library it was
renamed from; release notes from before the port live in that project's
history. This file is managed by semantic-release -- the first `scalo`
release and every change after it are recorded above this baseline entry.

## 2.28.6

Port baseline: `hyperi-pylib` renamed and de-branded to `scalo`, continuing
the v2.28.x version line (no version reset).
