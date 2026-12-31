# Changelog

## [0.3.37](https://github.com/gbasin/pandora/compare/v0.3.36...v0.3.37) (2026-12-31)


### Features

* **config:** select a worker recipe by remote job ([f21d3a1](https://github.com/gbasin/pandora/commit/f21d3a15e79753aaae7dbd53c2998823d6eea251))
* negotiate verified source deltas for opted-in overflow jobs ([#325](https://github.com/gbasin/pandora/issues/325)) ([0516bf0](https://github.com/gbasin/pandora/commit/0516bf09c96cdea994878a7b75d28af4653783a3))
* **worker:** qualify the full watchdog at release and isolate a smaller restore probe ([031820b](https://github.com/gbasin/pandora/commit/031820bc4f23d7d7d4d9570b7eeb99ff73fde9be))

## [0.3.36](https://github.com/gbasin/pandora/compare/v0.3.35...v0.3.36) (2026-12-30)


### Bug Fixes

* keep cleaning up when one run folder cannot be deleted ([#321](https://github.com/gbasin/pandora/issues/321)) ([18696a5](https://github.com/gbasin/pandora/commit/18696a5b5fbb4643c9672d35d8b53c9d1dc42368))

## [0.3.35](https://github.com/gbasin/pandora/compare/v0.3.34...v0.3.35) (2026-12-29)


### Bug Fixes

* deliver an oversized Boat result without its browser traces ([#314](https://github.com/gbasin/pandora/issues/314)) ([6bea1ec](https://github.com/gbasin/pandora/commit/6bea1ec8fd0a59886e17b3c98b4534dd02751b8a))
* give Boat VMs more time in the startup check and retry a failed one once ([#313](https://github.com/gbasin/pandora/issues/313)) ([401c593](https://github.com/gbasin/pandora/commit/401c5935992f9124e06439250011bfe9e792ae67))

## [0.3.34](https://github.com/gbasin/pandora/compare/v0.3.33...v0.3.34) (2026-12-29)


### Features

* collect unused goldens nightly and warn when container starts are slow ([#305](https://github.com/gbasin/pandora/issues/305)) ([0a97e9a](https://github.com/gbasin/pandora/commit/0a97e9a9d627dcfac3fa1615f1844bc9e7dc1eaa))


### Bug Fixes

* **overflow:** keep Boat relays through a locked ledger and restart dead ones ([#308](https://github.com/gbasin/pandora/issues/308)) ([a729af0](https://github.com/gbasin/pandora/commit/a729af0ce1d4a5b16cd284af02108819abeec317))
* **shards:** never read a batch record while it is being written ([#312](https://github.com/gbasin/pandora/issues/312)) ([f32f613](https://github.com/gbasin/pandora/commit/f32f6136f3546ee1c1621dfffdab0565b62ca6ec))
* **worker:** keep gc and the canary from overlapping ([#311](https://github.com/gbasin/pandora/issues/311)) ([002ebce](https://github.com/gbasin/pandora/commit/002ebce5acfe807fcbd64d2bbe1df7fd9ea83f75))

## [0.3.33](https://github.com/gbasin/pandora/compare/v0.3.32...v0.3.33) (2026-12-23)


### Bug Fixes

* keep the per-file input inventory out of the ledger ([#303](https://github.com/gbasin/pandora/issues/303)) ([e8b9c40](https://github.com/gbasin/pandora/commit/e8b9c40fab9586ed3783dc03570d2832c4b62498))
* read a job's recent durations from an index, not its whole history ([#302](https://github.com/gbasin/pandora/issues/302)) ([b5a90f9](https://github.com/gbasin/pandora/commit/b5a90f90ecf72586246c8a8f671f4f7c04351374))

## [0.3.32](https://github.com/gbasin/pandora/compare/v0.3.31...v0.3.32) (2026-12-22)


### Features

* **client:** say when a run was sent to a Boat overflow VM ([#291](https://github.com/gbasin/pandora/issues/291)) ([741295c](https://github.com/gbasin/pandora/commit/741295c73a6cce15f3e071459f34545bdeb61759))


### Bug Fixes

* read the ledger's newest rows through an index ([#300](https://github.com/gbasin/pandora/issues/300)) ([6c6a2bd](https://github.com/gbasin/pandora/commit/6c6a2bdcb97067e41fee8349562057e8b21b904e))

## [0.3.31](https://github.com/gbasin/pandora/compare/v0.3.30...v0.3.31) (2026-12-21)


### Bug Fixes

* accept `pandora status` as `pandora ps` ([#294](https://github.com/gbasin/pandora/issues/294)) ([cfe0fd6](https://github.com/gbasin/pandora/commit/cfe0fd6abf3924f4693526534e656a5b3b680d03))
* answer the health poll's ledger counts from indexes ([#293](https://github.com/gbasin/pandora/issues/293)) ([66c74e2](https://github.com/gbasin/pandora/commit/66c74e2cc3f4829d4e7e4d0678887ee7bbad0000))
* name `pandora logs` before PANDORA_OFF, and stop calling an idle pressure sample stale ([#296](https://github.com/gbasin/pandora/issues/296)) ([d3be538](https://github.com/gbasin/pandora/commit/d3be538981fe4b7e13daddd03e588fa89b7f712d))
* **overflow:** count the Boat dispatch wait from the claim ([#289](https://github.com/gbasin/pandora/issues/289)) ([af019d0](https://github.com/gbasin/pandora/commit/af019d0748f52f360daa0713c4fac2e5ecef6035))
* show no exit for a fell_back row in `pandora ps` ([#295](https://github.com/gbasin/pandora/issues/295)) ([33f94bf](https://github.com/gbasin/pandora/commit/33f94bf6b0472161f2af353e8e167db768ae859b))
* try a known-down worker when the job cannot fall back ([#292](https://github.com/gbasin/pandora/issues/292)) ([445218f](https://github.com/gbasin/pandora/commit/445218fc80e0740d0a2a13633455031a70ede88d))


### Documentation

* **notes:** walk through an overflow hedge between OVH and Boat ([#290](https://github.com/gbasin/pandora/issues/290)) ([f49a6cc](https://github.com/gbasin/pandora/commit/f49a6cc2063102a5423ea64b717eb31bfd29378c))
* say how to raise the worker's SSH session limits ([#297](https://github.com/gbasin/pandora/issues/297)) ([948c37f](https://github.com/gbasin/pandora/commit/948c37f34bb04ccf989fd76cf811de8ec60786b5))

## [0.3.30](https://github.com/gbasin/pandora/compare/v0.3.29...v0.3.30) (2026-12-08)


### Bug Fixes

* **incus:** retry golden identity writes on ETag conflicts ([c17de18](https://github.com/gbasin/pandora/commit/c17de18aa3677d0b1929130434d0df697d02c673))
* **incus:** serialize cold golden preparation ([#288](https://github.com/gbasin/pandora/issues/288)) ([173594b](https://github.com/gbasin/pandora/commit/173594b39d9f14f37ed37fa5668692c09eb960e1))
* preserve rejected Boat result evidence ([7e60f28](https://github.com/gbasin/pandora/commit/7e60f28dc91ad1f5f2c7c2899f34ea10a6827557))
* prevent Git attribute capture from deadlocking on macOS ([#286](https://github.com/gbasin/pandora/issues/286)) ([8824950](https://github.com/gbasin/pandora/commit/882495051f436d8d3f3cf5020d8c1cd99632b015))
* report terminal Boat runs without a result ([67b09fc](https://github.com/gbasin/pandora/commit/67b09fc9620fdc1125d48ceba7a6113a88f56ec6))
* report terminal Boat runs without a result ([4924797](https://github.com/gbasin/pandora/commit/492479751636dad98122858b3aa7521fe35e26b5))

## [0.3.29](https://github.com/gbasin/pandora/compare/v0.3.28...v0.3.29) (2026-11-19)


### Bug Fixes

* end a pre-accept run on cancel, a departed caller or a stalled freeze ([#280](https://github.com/gbasin/pandora/issues/280)) ([e548187](https://github.com/gbasin/pandora/commit/e5481871ef1d0185a8e81ce3f7bba501c001a89f))
* say why a worker health probe failed ([#281](https://github.com/gbasin/pandora/issues/281)) ([5bee094](https://github.com/gbasin/pandora/commit/5bee0940841b3e370bf7509e688006a7d915abca))

## [0.3.28](https://github.com/gbasin/pandora/compare/v0.3.27...v0.3.28) (2026-11-19)


### Bug Fixes

* send the overflow manifest once ([#278](https://github.com/gbasin/pandora/issues/278)) ([b1de53d](https://github.com/gbasin/pandora/commit/b1de53dec6bf91473c613da1747dd489bc6963f4))

## [0.3.27](https://github.com/gbasin/pandora/compare/v0.3.26...v0.3.27) (2026-11-17)


### Bug Fixes

* report Boat dispatch timeouts ([#276](https://github.com/gbasin/pandora/issues/276)) ([6b65d20](https://github.com/gbasin/pandora/commit/6b65d201b3b6fa36c357333cd03b2b405df6de08))

## [0.3.26](https://github.com/gbasin/pandora/compare/v0.3.25...v0.3.26) (2026-11-17)


### Bug Fixes

* identify overflow requests to the public broker ([#274](https://github.com/gbasin/pandora/issues/274)) ([0ce3889](https://github.com/gbasin/pandora/commit/0ce3889d3094b931249806a8f2ab7847efeb303a))

## [0.3.25](https://github.com/gbasin/pandora/compare/v0.3.24...v0.3.25) (2026-11-17)


### Features

* route eligible queued jobs through Boat overflow ([#271](https://github.com/gbasin/pandora/issues/271)) ([beda1b2](https://github.com/gbasin/pandora/commit/beda1b21b65f1e56cfed8a628b8b81d182f72100))

## [0.3.24](https://github.com/gbasin/pandora/compare/v0.3.23...v0.3.24) (2026-11-16)


### Bug Fixes

* recheck cached worker health after daemon restart ([#269](https://github.com/gbasin/pandora/issues/269)) ([e23047e](https://github.com/gbasin/pandora/commit/e23047e461a51cc5ccbb23ecfafd1d091fa3cdd1))

## [0.3.23](https://github.com/gbasin/pandora/compare/v0.3.22...v0.3.23) (2026-11-16)


### Bug Fixes

* keep worker health probes lightweight and schedule source cleanup separately ([#267](https://github.com/gbasin/pandora/issues/267)) ([bd55182](https://github.com/gbasin/pandora/commit/bd551820ef163b3f1a6f3b00565e660e7db762c6))

## [0.3.22](https://github.com/gbasin/pandora/compare/v0.3.21...v0.3.22) (2026-11-12)


### Bug Fixes

* retain all finished runs and expire orphaned queue entries ([#265](https://github.com/gbasin/pandora/issues/265)) ([e185519](https://github.com/gbasin/pandora/commit/e185519422d5f8eb62e13561d99fd4bcc5f30e9e))

## [0.3.21](https://github.com/gbasin/pandora/compare/v0.3.20...v0.3.21) (2026-10-28)


### Bug Fixes

* bound stats result retention and stream history ([#264](https://github.com/gbasin/pandora/issues/264)) ([ebc2ba1](https://github.com/gbasin/pandora/commit/ebc2ba14eff711180a9375793d652eea850b09a7))
* explain execution reuse rejection details ([#263](https://github.com/gbasin/pandora/issues/263)) ([c8d4d32](https://github.com/gbasin/pandora/commit/c8d4d32c99877fe725e76ed356ea7a52cd97dbe1))
* restore full CI observations and expose reuse diagnostics ([#261](https://github.com/gbasin/pandora/issues/261)) ([9a898e2](https://github.com/gbasin/pandora/commit/9a898e2ffe2ed7421c2bb977db57aaebc8fac976))

## [0.3.20](https://github.com/gbasin/pandora/compare/v0.3.19...v0.3.20) (2026-10-14)


### Features

* verify complete execution units for selective CI reuse ([#258](https://github.com/gbasin/pandora/issues/258)) ([1bbc242](https://github.com/gbasin/pandora/commit/1bbc242d2f19c69aab1cbb6a946e5f40dbdbb6dc))

## [0.3.19](https://github.com/gbasin/pandora/compare/v0.3.18...v0.3.19) (2026-10-14)


### Features

* retain executions and add shared reuse matching ([#255](https://github.com/gbasin/pandora/issues/255)) ([dea8acc](https://github.com/gbasin/pandora/commit/dea8accb6f840fdd4496cae27aaf316b2ebd2607))
* support separate local commands for remote jobs ([#256](https://github.com/gbasin/pandora/issues/256)) ([9a3c86a](https://github.com/gbasin/pandora/commit/9a3c86a2adbfa96961274aefb171d2aab4d2cd13))

## [0.3.18](https://github.com/gbasin/pandora/compare/v0.3.17...v0.3.18) (2026-10-12)


### Features

* sign typed observations for planned browser suites ([#253](https://github.com/gbasin/pandora/issues/253)) ([ee0bf70](https://github.com/gbasin/pandora/commit/ee0bf7098c06df1375cf6ac123227d3a45fd8e02))

## [0.3.17](https://github.com/gbasin/pandora/compare/v0.3.16...v0.3.17) (2026-10-09)


### Features

* measure signed worker test observations without skipping CI ([2867111](https://github.com/gbasin/pandora/commit/2867111b999249ac099347cdaa27f51a25af36be))
* publish signed test observations without enabling CI skips ([b36d612](https://github.com/gbasin/pandora/commit/b36d612f24f0aa29f8b41ec037c055ab86fb1570))


### Bug Fixes

* contain pathological observation report parsing ([6031af8](https://github.com/gbasin/pandora/commit/6031af8f8caae7056ea99b01f0d56a31015b5654))
* distinguish empty CI selections from missing observations ([dee263f](https://github.com/gbasin/pandora/commit/dee263f0b06bea1b78be93daef64edac72d0dddc))
* distinguish repeated parameterized cases by collection position ([2929330](https://github.com/gbasin/pandora/commit/2929330c874cf866513628c92f1d87b4e4b4283c))
* retain observations when imported tests lack locations ([94322d4](https://github.com/gbasin/pandora/commit/94322d42219a1456b7ce9f0ee10623aa479fa36c))
* retain test observations when imported cases lack locations ([a5f6875](https://github.com/gbasin/pandora/commit/a5f6875a26d72785b0881133d76cf469962f7c73))

## [0.3.16](https://github.com/gbasin/pandora/compare/v0.3.15...v0.3.16) (2026-10-07)


### Features

* record source-transfer timings and rsync counters ([#239](https://github.com/gbasin/pandora/issues/239)) ([5729db5](https://github.com/gbasin/pandora/commit/5729db530faa4e274196b7f5654bb519751723da))

## [0.3.15](https://github.com/gbasin/pandora/compare/v0.3.14...v0.3.15) (2026-10-06)


### Features

* preview source snapshots with pandora manifest ([#236](https://github.com/gbasin/pandora/issues/236)) ([a5365ab](https://github.com/gbasin/pandora/commit/a5365abba3353be90f20a7cf48cbc62d6ea735da))

## [0.3.14](https://github.com/gbasin/pandora/compare/v0.3.13...v0.3.14) (2026-10-06)


### Features

* **doctor:** diagnose recorded runs without live probes ([#234](https://github.com/gbasin/pandora/issues/234)) ([535e51c](https://github.com/gbasin/pandora/commit/535e51c73a299a804e16504b9615e52f5ddcb0a6))

## [0.3.13](https://github.com/gbasin/pandora/compare/v0.3.12...v0.3.13) (2026-10-06)


### Features

* **diagnostics:** record source-capture phase timings ([#230](https://github.com/gbasin/pandora/issues/230)) ([259383b](https://github.com/gbasin/pandora/commit/259383bdc1a6446bcbe4e54edb1925e761bf34ea))
* pin goldens to their base image and root lockfiles ([#222](https://github.com/gbasin/pandora/issues/222)) ([c91e47c](https://github.com/gbasin/pandora/commit/c91e47cab6e806e42aef2c8aa59c6cb9cf19a028))
* refuse to sign a verdict while the worker has drifted ([#221](https://github.com/gbasin/pandora/issues/221)) ([c941c46](https://github.com/gbasin/pandora/commit/c941c46d425253c687c48078e3f7a4b732b8b7b7))
* verdict ref prune workflow and the consumer runbook ([#220](https://github.com/gbasin/pandora/issues/220)) ([7af04f8](https://github.com/gbasin/pandora/commit/7af04f87d35dcc6ff97d0cdd061cca610be967be))


### Bug Fixes

* **config:** refuse settings that never affected behavior ([#225](https://github.com/gbasin/pandora/issues/225)) ([e12b0eb](https://github.com/gbasin/pandora/commit/e12b0eba5f9855e438b1c978c8c5113f8d4e711b))
* **cpu:** report successful repins and the final placement ([#229](https://github.com/gbasin/pandora/issues/229)) ([5059e51](https://github.com/gbasin/pandora/commit/5059e511b4243c138b1d498c513cc2d566b2a0c9))
* **executor:** read completion before draining command logs ([#233](https://github.com/gbasin/pandora/issues/233)) ([5956eb8](https://github.com/gbasin/pandora/commit/5956eb830eac0afa6716261952ea9eb5bfca280d))
* **goldens:** retain recipe identity on the golden instance ([#231](https://github.com/gbasin/pandora/issues/231)) ([6f637ec](https://github.com/gbasin/pandora/commit/6f637ec6cda8bc86ea8815211215fcb4a0f82af6))
* **help:** align queue and daemon messages with behavior ([#227](https://github.com/gbasin/pandora/issues/227)) ([92bc3e5](https://github.com/gbasin/pandora/commit/92bc3e542fd25cb57c4a20b4342cbb7b858f9b02))
* **receipts:** exclude shared extents and special mode bits ([#228](https://github.com/gbasin/pandora/issues/228)) ([b4d7454](https://github.com/gbasin/pandora/commit/b4d7454cd2f45dcfcd6e1e67af230ddea2b0d71a))
* **shards:** settle finished holders before respawn decisions ([#232](https://github.com/gbasin/pandora/issues/232)) ([a508f64](https://github.com/gbasin/pandora/commit/a508f64d71bacf90aa5300dbdb8527803ca2d81a))
* tree parity for signed verdicts ([secrets] example files, Git LFS) and tree_from ([#224](https://github.com/gbasin/pandora/issues/224)) ([0f7e90c](https://github.com/gbasin/pandora/commit/0f7e90c2135045c1caa615f8f5dec2d98ccaf7fc))
* **writeback:** preserve local files displaced at publication ([#226](https://github.com/gbasin/pandora/issues/226)) ([7ad7ee5](https://github.com/gbasin/pandora/commit/7ad7ee5e47d9fab7472aaa2af0e39b26c02b4821))

## [0.3.12](https://github.com/gbasin/pandora/compare/v0.3.11...v0.3.12) (2026-10-05)


### Features

* publish signed run verdicts as git refs (client side) ([#211](https://github.com/gbasin/pandora/issues/211)) ([8ad5376](https://github.com/gbasin/pandora/commit/8ad5376a4f30f0fb0748123dc8c6f6f2078ebea1))
* signed run verdicts, engine and worker side ([#212](https://github.com/gbasin/pandora/issues/212)) ([bc03d01](https://github.com/gbasin/pandora/commit/bc03d01e4a4ab4ed503863026d255dde06bbbdca))
* signed verdicts in CI for Pandora's own suite ([#210](https://github.com/gbasin/pandora/issues/210)) ([6fa275e](https://github.com/gbasin/pandora/commit/6fa275e652c53de4ffda56652be7e6201e25f64b))


### Bug Fixes

* queued runs wait for the disk floor instead of skipping it ([#209](https://github.com/gbasin/pandora/issues/209)) ([01fcf11](https://github.com/gbasin/pandora/commit/01fcf11c92f151bae27cd224bb18531eca789afa)), closes [#142](https://github.com/gbasin/pandora/issues/142)
* the canary's file hog writes its own working set ([#214](https://github.com/gbasin/pandora/issues/214)) ([3ac4c2f](https://github.com/gbasin/pandora/commit/3ac4c2f73bfea0aaa25278b773be2677afa8c1c2))


### Documentation

* note on the signed verdicts cut-over ([#218](https://github.com/gbasin/pandora/issues/218)) ([d454607](https://github.com/gbasin/pandora/commit/d45460715e8bbc55db3345ee0dc412ce279eb965))

## [0.3.11](https://github.com/gbasin/pandora/compare/v0.3.10...v0.3.11) (2026-10-03)


### Bug Fixes

* oom hint names a real cure at xlarge and during prepare_command ([#204](https://github.com/gbasin/pandora/issues/204)) ([202f4ea](https://github.com/gbasin/pandora/commit/202f4eacfbc595d30b4e54bf00c46961d3f3ae05)), closes [#200](https://github.com/gbasin/pandora/issues/200)
* pin runs to whole cores and report physical cores in PANDORA_CPUS ([#205](https://github.com/gbasin/pandora/issues/205)) ([a7fcc2d](https://github.com/gbasin/pandora/commit/a7fcc2d162e9eecea3e88ef69b66ddd8e5f7a155)), closes [#201](https://github.com/gbasin/pandora/issues/201)

## [0.3.10](https://github.com/gbasin/pandora/compare/v0.3.9...v0.3.10) (2026-10-02)


### Bug Fixes

* never learn the size ceiling below the declared class ([#202](https://github.com/gbasin/pandora/issues/202)) ([a1f1b35](https://github.com/gbasin/pandora/commit/a1f1b355bdde441af581fd918e1079828c4b3ddb))

## [0.3.9](https://github.com/gbasin/pandora/compare/v0.3.8...v0.3.9) (2026-10-02)


### Bug Fixes

* build the memory-thrash oom hint from measured memory and the class used ([#197](https://github.com/gbasin/pandora/issues/197)) ([a7b8e20](https://github.com/gbasin/pandora/commit/a7b8e209eec212bcb46fe80e2925f980f2b4fa06)), closes [#193](https://github.com/gbasin/pandora/issues/193)

## [0.3.8](https://github.com/gbasin/pandora/compare/v0.3.7...v0.3.8) (2026-10-02)


### Bug Fixes

* release finished runs from the daemon's memory ([#195](https://github.com/gbasin/pandora/issues/195)) ([#196](https://github.com/gbasin/pandora/issues/196)) ([52e9b92](https://github.com/gbasin/pandora/commit/52e9b92f3bc5657841611ef95aa5a517c488d12e))

## [0.3.7](https://github.com/gbasin/pandora/compare/v0.3.6...v0.3.7) (2026-09-28)


### Bug Fixes

* two macOS CI flakes — a health write after stop, and a second-tick racy index ([#191](https://github.com/gbasin/pandora/issues/191)) ([17a7530](https://github.com/gbasin/pandora/commit/17a7530948ad9cc137e76af7b820879a31edeadb))

## [0.3.6](https://github.com/gbasin/pandora/compare/v0.3.5...v0.3.6) (2026-09-28)


### Features

* pin each run's visible cores instead of dividing them by lanes ([#189](https://github.com/gbasin/pandora/issues/189)) ([8741664](https://github.com/gbasin/pandora/commit/874166463a13388dd783aaca67331776a9dd5354))

## [0.3.5](https://github.com/gbasin/pandora/compare/v0.3.4...v0.3.5) (2026-09-26)


### Features

* queue-fed shard dispatch (strategy = "queue") ([#186](https://github.com/gbasin/pandora/issues/186)) ([82f5582](https://github.com/gbasin/pandora/commit/82f558259fa003aeef65394be95a685e6b162123))

## [0.3.4](https://github.com/gbasin/pandora/compare/v0.3.3...v0.3.4) (2026-09-26)


### Features

* {argN} templating in declared output paths ([#185](https://github.com/gbasin/pandora/issues/185)) ([007899b](https://github.com/gbasin/pandora/commit/007899ba70f04802671a274d25d92da9bc480723))

## [0.3.3](https://github.com/gbasin/pandora/compare/v0.3.2...v0.3.3) (2026-09-26)


### Bug Fixes

* source-manifest integrity, hint-rule rollup, per-run Perfetto trace ([#183](https://github.com/gbasin/pandora/issues/183)) ([d706c95](https://github.com/gbasin/pandora/commit/d706c95a828fd163abea5418b625e6a50df53393))


### Documentation

* install lands a release, and the fallback table names engine-version ([#171](https://github.com/gbasin/pandora/issues/171)) ([69927a1](https://github.com/gbasin/pandora/commit/69927a19a8cb4f14c2eb1044b2874d6498ac4a46))
* scrub consumer names and host details from the public tree ([#174](https://github.com/gbasin/pandora/issues/174)) ([3cf0747](https://github.com/gbasin/pandora/commit/3cf074794c6d6f3f1d461d9c5007f19d4102d743))
* the gateway e2e installs the block directly, not via provision ([#169](https://github.com/gbasin/pandora/issues/169)) ([0c69eae](https://github.com/gbasin/pandora/commit/0c69eae94badd87d49c550681d7a240f4ed6bbe7))

## [0.3.2](https://github.com/gbasin/pandora/compare/v0.3.1...v0.3.2) (2026-09-26)


### Bug Fixes

* the release upload runs where gh is not installed ([#166](https://github.com/gbasin/pandora/issues/166)) ([20d2dbd](https://github.com/gbasin/pandora/commit/20d2dbdbb4627e0fd75672f49e8ae91403d2647a))

## [0.3.1](https://github.com/gbasin/pandora/compare/v0.3.0...v0.3.1) (2026-09-26)


### Features

* add Mac evaluation resource sampler ([#50](https://github.com/gbasin/pandora/issues/50)) ([a217cc5](https://github.com/gbasin/pandora/commit/a217cc5b3a0d90f806dd0b8726e78cedf1120067))
* add surface parent dispatch adapter ([4cb10ed](https://github.com/gbasin/pandora/commit/4cb10ed30e7127939bc143a25f7b531b01e06999))
* admit remote validation in durable FIFO order ([44a6f4f](https://github.com/gbasin/pandora/commit/44a6f4f32e8ed31ce772961c7648b13aee5b4f0b))
* bound artifact delivery with same-attempt recovery ([#47](https://github.com/gbasin/pandora/issues/47)) ([b7791cc](https://github.com/gbasin/pandora/commit/b7791cc7eac28f4e6c568eb14ab3b33eca0bfa50))
* define surface shard plans ([a2367c8](https://github.com/gbasin/pandora/commit/a2367c850925670c59aac588214311d0e6a10e99))
* fetch and install a published release; a bare `pandora upgrade` means the latest ([#162](https://github.com/gbasin/pandora/issues/162)) ([412da0c](https://github.com/gbasin/pandora/commit/412da0c219ec9a84421ea38e59676c207f51bf80))
* integrate focused journey expectation return and retry ([3e930da](https://github.com/gbasin/pandora/commit/3e930da79a6d00ca441db39e1e15cc0413a94984))
* integrate surface shards with worker receipts and output return ([6f81e21](https://github.com/gbasin/pandora/commit/6f81e21931d885b228a9a5ff53fc36617c951032))
* reserve queued images and collect acknowledged unused build tags ([20fa022](https://github.com/gbasin/pandora/commit/20fa022fdd9381eddfecdd1d03ad09d980f8734c))
* resolve expectation conflicts with durable local acceptance ([#46](https://github.com/gbasin/pandora/issues/46)) ([c50e15d](https://github.com/gbasin/pandora/commit/c50e15d0cb7bc3479340af432d645bddd6b618e1))
* return focused journey update proposals ([e275330](https://github.com/gbasin/pandora/commit/e2753306bbdd79b93d46bc5f1369b0616c578441))
* route an isolated service-backed journey through SSH ([5b82b45](https://github.com/gbasin/pandora/commit/5b82b4547c1c1b18c635257e69cf778955bd6cdc))
* route scoped Docker build and run workflows over SSH ([4b01422](https://github.com/gbasin/pandora/commit/4b0142253a1be1989b5daca71a638393d2ba491b))
* route surface validation through planner ([3fa7753](https://github.com/gbasin/pandora/commit/3fa7753dac36619b825c91bf4f777f91c1ce193b))
* teammate keys on a shared worker get a gateway, not a shell ([#161](https://github.com/gbasin/pandora/issues/161)) ([5c8a10a](https://github.com/gbasin/pandora/commit/5c8a10a9d5c61a109aa38252c510f7905a192dc9))


### Bug Fixes

* abandon never registered worker request ([6381a3a](https://github.com/gbasin/pandora/commit/6381a3a18ec446fc130bc494acfc2fac05ed8866))
* abandon never registered worker request ([#60](https://github.com/gbasin/pandora/issues/60)) ([5268be5](https://github.com/gbasin/pandora/commit/5268be5dbd7444d064d7adc818008ac82644a944))
* assemble generated surface outputs for delivery ([fda1b08](https://github.com/gbasin/pandora/commit/fda1b089540e7d47f3b47c5c4cf902eb38cd0039))
* authenticate surface aggregates and preserve stopped admission ([d8f4ce2](https://github.com/gbasin/pandora/commit/d8f4ce21fc11afa18c92d7ae22023c084145fbf7))
* bind surface parent invocation evidence ([9b28c9a](https://github.com/gbasin/pandora/commit/9b28c9abb866d0d122d74bdb2fe9dbe2600649bd))
* clarify Docker image inputs and automatic outputs ([70e9964](https://github.com/gbasin/pandora/commit/70e99640a9b8a0f25964db3ceb33a4b96b628ab9))
* clean surface containers after worker death ([#52](https://github.com/gbasin/pandora/issues/52)) ([72826e0](https://github.com/gbasin/pandora/commit/72826e0636eacfd8324d5a1a4e2333719e263eea))
* configure pandora queue deadlines ([c331123](https://github.com/gbasin/pandora/commit/c331123d9642e7fc66e84b7f8cec07627be915aa))
* distinguish admitted resource owners from abandoned work ([#43](https://github.com/gbasin/pandora/issues/43)) ([c7bd5bd](https://github.com/gbasin/pandora/commit/c7bd5bdadf55e8b4add0da14dda025a447eb47aa))
* fail closed on malformed admission receipts ([e779a84](https://github.com/gbasin/pandora/commit/e779a84760d4a28470be90094f1d947180f114fa))
* harden surface shard evidence ([e38dc32](https://github.com/gbasin/pandora/commit/e38dc3232800181c0e10791dae34428841a43ff6))
* isolate source reuse by repository and protect transfer seeds ([c7f8e4b](https://github.com/gbasin/pandora/commit/c7f8e4ba5a973e3e935f2830274f2fb80587cb6d))
* make surface evidence canonical across runtimes ([9392ddf](https://github.com/gbasin/pandora/commit/9392ddf29adc1586ed8ff5f16819f4251846efad))
* own dependency builders through recoverable cleanup ([#39](https://github.com/gbasin/pandora/issues/39)) ([4ea643b](https://github.com/gbasin/pandora/commit/4ea643b3e62d6a68bf1ab57350727857dddcb98b))
* own Docker builders through verified cleanup ([#40](https://github.com/gbasin/pandora/issues/40)) ([bcf766c](https://github.com/gbasin/pandora/commit/bcf766ca038a44c5b5c4a0070972eed783aad5f9))
* pin dependency images through verified worker cleanup ([#38](https://github.com/gbasin/pandora/issues/38)) ([0dc754b](https://github.com/gbasin/pandora/commit/0dc754bb18ce8611f4323af89b0d79192328a360))
* preserve keep-going grep patterns ([24031db](https://github.com/gbasin/pandora/commit/24031dbc63690cedb0f546233778326bcb3b1f2a))
* preserve routing limits in Codex shells ([#53](https://github.com/gbasin/pandora/issues/53)) ([66b5c09](https://github.com/gbasin/pandora/commit/66b5c090fc64b1b2347ceb26841e90e7b35a0401))
* remove only inspected attempt-owned Docker resources ([#48](https://github.com/gbasin/pandora/issues/48)) ([903d2d3](https://github.com/gbasin/pandora/commit/903d2d3767d3a0b497ac17545491473c67a5548a))
* retain surface screenshots without changing compiled input ([0eaa524](https://github.com/gbasin/pandora/commit/0eaa52462b0a12a3d70b4a23c1d58ec3d7127896))
* verify stopped container ownership before retention ([#45](https://github.com/gbasin/pandora/issues/45)) ([1ed79b3](https://github.com/gbasin/pandora/commit/1ed79b3989911ca16da55eaa807fcc1256ade37e))


### Performance Improvements

* cache verified worker helpers and reuse SSH connections ([c5382ee](https://github.com/gbasin/pandora/commit/c5382eed758054808cd465495b87da92b1621dbc))


### Documentation

* --help states the installed-but-silent daemon rule ([#107](https://github.com/gbasin/pandora/issues/107)) ([50fc57d](https://github.com/gbasin/pandora/commit/50fc57d7d7967da9d831043508f5d4f2742d8da2))
* clarify image reservation timing ([1d4a30f](https://github.com/gbasin/pandora/commit/1d4a30f93da4be87c5924e08b593b42f5ac831bc))
* compare native BuildKit and Mutagen against the remote workflow contract ([8978b38](https://github.com/gbasin/pandora/commit/8978b38ffad29c905f4eddbf9085657e52831aa5))
* normalize copied build log whitespace ([1339590](https://github.com/gbasin/pandora/commit/13395903e5a9ab226dca207c25e0885928522854))
* normalize whitespace in recorded build logs ([49c4c4d](https://github.com/gbasin/pandora/commit/49c4c4d16358a80928077794974d07dcdd1dc416))
* reconcile v0.1 command contract ([68921bd](https://github.com/gbasin/pandora/commit/68921bd96f39b90f1ce05a1717d299d2c3dfc9c4))
* reconcile v0.1 command contract ([8191777](https://github.com/gbasin/pandora/commit/8191777f1ff10946783f97dba6c89d3272df35ee))
* record background-work ideas for agent software factories ([#44](https://github.com/gbasin/pandora/issues/44)) ([370b7d8](https://github.com/gbasin/pandora/commit/370b7d8f628797a862ecdd26490a4a46f1eba35b))
* record integrated journey update behavior and VM evidence ([3e9e736](https://github.com/gbasin/pandora/commit/3e9e736a9e620a533226ab920fd70c79d7ed3f62))
* record journey update and sharding stress test ([a5f0a8e](https://github.com/gbasin/pandora/commit/a5f0a8e0f8ba1688c03563a0ea0797ade7f3f182))
* record manifest transfer latency and admission race ([b9e18e4](https://github.com/gbasin/pandora/commit/b9e18e4b251c0387beadbb100e77283a131a5734))
* record multi-tenant direction and utilization reasoning ([#41](https://github.com/gbasin/pandora/issues/41)) ([60261ec](https://github.com/gbasin/pandora/commit/60261ec3e56b38b1205d1cb896842ccbec8ef018))
* require twelve-session readiness evidence ([30258b9](https://github.com/gbasin/pandora/commit/30258b98fc82dfc45c61815a5073325f87ea6b6c))
* restore v0.1 Docker scope details ([215d283](https://github.com/gbasin/pandora/commit/215d28317f7e49a0812b8a45833171c765470fa5))
* scope heavy tests, tracked updates and shard execution ([924da37](https://github.com/gbasin/pandora/commit/924da37be7266474196ec6e5c19db2a8fdaf0863))
* specify v0.1 remote workflow contract and evaluation ([a301baa](https://github.com/gbasin/pandora/commit/a301baa8105890487f0d9bb3f9aa1f1593e99321))

## v0.2 (2026-09)

The machine-wide `pnpm` shim, the per-user daemon, per-repository
`pandora.toml` and enrollment, snapshot installs under
`~/.local/share/pandora/versions` with `current` flipped after a drain,
a local lane with one memory budget, remote runs in fresh Incus instances
cloned from a golden image, sharded fan-out, and two-phase write-back for
`--update`. Exit codes 64, 70, 75, 124 and 130 are the caller contract.
The v0.1.1 Docker profile is not carried over.

## v0.1.1 (2026-09)

Per-session launcher routing (`experiments/routing/launch.py`) with a
Docker execution profile. Twelve-agent baseline in
`notes/v0.1.1-validation-2026-09-21.md`.

## v0.1 (2026-09)

First contract: a scheduler that claims a repository's heavy commands and
runs them on a shared worker. `notes/v0.1-contract.md`.
