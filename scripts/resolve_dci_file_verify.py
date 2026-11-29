"""Original-file DCI comparison and independent parsed-projection binding.

The caller separately proves official export provenance, current ownership,
stage, version, pipeline and source-clock context. Nothing here grants writes,
validates live Resolve state or approves rendered pictures.
"""
from __future__ import annotations
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tempfile
from scripts.source_color_registry import _read_regular, _object
from scripts.resolve_dci_xml import inspect_dci_gallery_xml, verify_dci_preview_jpeg, _native_xml

MAX_FILE = 16 * 1024 * 1024
SHA = re.compile(r'[0-9a-f]{64}')


# Frozen codec closure from the release manifests. These pins are part of this
# verifier module and therefore of the executing candidate code fingerprint.
CODEC_FILES = (
    ('vendor/davinci-resolve-mcp/LICENSE', 'ab45769f0fc180bec9877e050c5467283f4c023e8571a44780195dc16d764d97'),
    ('vendor/davinci-resolve-mcp/node_modules/fzstd/LICENSE', '62249119bb7df6e54300f37a37145c26a6d4420410aac8881a119c5b427cf751'),
    ('vendor/davinci-resolve-mcp/node_modules/fzstd/esm/index.mjs', '1a901fc5a58c349bbdb4f2aa1e688637ef56891ec58243a9f0cd863166b0d2a4'),
    ('vendor/davinci-resolve-mcp/node_modules/fzstd/lib/index.js', '0405645033c87f066af0f5d549016660f422a60a7a1abd0fc116f2dc66dee95d'),
    ('vendor/davinci-resolve-mcp/node_modules/fzstd/package.json', 'e339e1eda5d0a30fc7cb8fef70378836cc80d27c1fa6ce7a1232080788d4fc15'),
    ('vendor/davinci-resolve-mcp/node_modules/uuid/LICENSE.md', 'beaa6b04fb82e41dd2ad679e19e27953afb5999b1abbb455b6564e78ebfeb332'),
    ('vendor/davinci-resolve-mcp/node_modules/uuid/dist/cjs/index.js', '22b5ab1089b5c33049fda7774213bc442dcbb455b083c4b6250d9eaa3d3dca0e'),
    ('vendor/davinci-resolve-mcp/node_modules/uuid/dist/cjs/max.js', 'd163efcf7f2dab3aac090e475d23b70f55e17d7d9857b62b2b5376b04a01d78c'),
    ('vendor/davinci-resolve-mcp/node_modules/uuid/dist/cjs/md5.js', 'c390019956471f76354d75b61701a4710e096377b89cadef354fe6ba0ce8bee2'),
    ('vendor/davinci-resolve-mcp/node_modules/uuid/dist/cjs/native.js', '951f4974e6f2ddeac9e02133b73c742e106f895e7efeac3e32cb36f630f23450'),
    ('vendor/davinci-resolve-mcp/node_modules/uuid/dist/cjs/nil.js', '6565dd5b2084d594da0ed0d37f31499b6cdc55ca73ba6c46dd8417efcb558932'),
    ('vendor/davinci-resolve-mcp/node_modules/uuid/dist/cjs/package.json', 'dbf8353f77358bc12169b7bb7301e1978d5b503e002ee927229a8993672818fc'),
    ('vendor/davinci-resolve-mcp/node_modules/uuid/dist/cjs/parse.js', '59be9952d92d9939a08cd89d769336116716ea45148fb169010d9d00d0147d6f'),
    ('vendor/davinci-resolve-mcp/node_modules/uuid/dist/cjs/regex.js', '2f77679506ef5d2770f7a5889fc724f9cb6ea265f2316654f8ba0d2fab200b67'),
    ('vendor/davinci-resolve-mcp/node_modules/uuid/dist/cjs/rng.js', '8a1485ba1fe28d4d6ca5b41a30b522da73b3b9e566e8798de29a1fcd5e9d2ec2'),
    ('vendor/davinci-resolve-mcp/node_modules/uuid/dist/cjs/sha1.js', '82007a13729350dfeec44bdcbe299e5e9fd1ed7567e3d799f797bd84d0e5f4f7'),
    ('vendor/davinci-resolve-mcp/node_modules/uuid/dist/cjs/stringify.js', '154caa4a1bef53d3bb336c0451bd42c87b38bed56bbd32c51ff09d25664251cb'),
    ('vendor/davinci-resolve-mcp/node_modules/uuid/dist/cjs/v1.js', 'ab103eb50addc408f0e773ee1e112e61ff10e8bf4fff54a1ce6d58c03cb6809d'),
    ('vendor/davinci-resolve-mcp/node_modules/uuid/dist/cjs/v1ToV6.js', '104bb70bb256d18d3a25fb392462296f0440a0f3e0dd6d3d5f6600eddb312692'),
    ('vendor/davinci-resolve-mcp/node_modules/uuid/dist/cjs/v3.js', '8a2536068ae46c8de0bf92285ae2042907cc48036fe16221394960ff502d8a29'),
    ('vendor/davinci-resolve-mcp/node_modules/uuid/dist/cjs/v35.js', '9691294997fec5c0ebefbabef0f81413932f23d49a89fb03d44ae98e8d27a155'),
    ('vendor/davinci-resolve-mcp/node_modules/uuid/dist/cjs/v4.js', '6b50a22ef711d3028fa7231543d10f44c7bc07cf55913e027f24aa153cc1ac5d'),
    ('vendor/davinci-resolve-mcp/node_modules/uuid/dist/cjs/v5.js', '3af0404ae46e84fb34b0e2ccedac1595f0a6f8f609572fb4304da377625ead6f'),
    ('vendor/davinci-resolve-mcp/node_modules/uuid/dist/cjs/v6.js', 'eb3c940e0c2de0c7cc9fdb7487fff7d5b041cb8cf4c2a20bc115385cafc27d2f'),
    ('vendor/davinci-resolve-mcp/node_modules/uuid/dist/cjs/v6ToV1.js', 'fde1e8251afa5b782b903bae7b17b410819c3e8421460b6fffeec399fc6cf086'),
    ('vendor/davinci-resolve-mcp/node_modules/uuid/dist/cjs/v7.js', 'e9f3c349fb16ad9fa90fd5de40edb492ea0ee02d003fe0719d198f4dfcbd992f'),
    ('vendor/davinci-resolve-mcp/node_modules/uuid/dist/cjs/validate.js', 'da5822aa41665cdf2ddd41dbef18fd9d78c48ec819c18a707a73c15c7f6254ea'),
    ('vendor/davinci-resolve-mcp/node_modules/uuid/dist/cjs/version.js', '850710c3f67fa6177066ba792ddaa865a98c83516ebb3a34f4ad269a5f3c0346'),
    ('vendor/davinci-resolve-mcp/node_modules/uuid/package.json', 'e5ebc4600db1bfcb5c00d8cc3430d869bdbe229c8d46b4bfac06ab2dfc180c39'),
    ('vendor/davinci-resolve-mcp/node_modules/zod/LICENSE', '3f1189b28e3866e0d979968d466b78f813f76827cfdca1fbb124cc0a5c8841f8'),
    ('vendor/davinci-resolve-mcp/node_modules/zod/index.js', '6419c4ac0e637ff08463083e31886d10354f74cbcc4e584400b2b837e39ac881'),
    ('vendor/davinci-resolve-mcp/node_modules/zod/package.json', '70eedbe34fd52385a4ae2f3e5759b19682189f0118ea73a6e7c32c677f61668e'),
    ('vendor/davinci-resolve-mcp/node_modules/zod/v3/ZodError.js', 'f5ac9e86b92e201d41e294d7aa35986a2aa28829e1bcc8ac25f7c8dce0674b99'),
    ('vendor/davinci-resolve-mcp/node_modules/zod/v3/errors.js', 'd40831f478288d76e82bbbcc3b7e95c8513b6e76471f2d49a37c979bc57d492d'),
    ('vendor/davinci-resolve-mcp/node_modules/zod/v3/external.js', '5d26d2e47e2352def36f89a3e8bf8581da22b7f857e07ef3114cd52cf4813445'),
    ('vendor/davinci-resolve-mcp/node_modules/zod/v3/helpers/errorUtil.js', '68589c0cf44c8b4ad19b77418f53caad2cd1dbc8d714f526e1876ebdee4828c5'),
    ('vendor/davinci-resolve-mcp/node_modules/zod/v3/helpers/parseUtil.js', 'b57484013bb360bac2e334d58fcd5f6cbfa63ffcc7d8ff3dbbb3380ca659b956'),
    ('vendor/davinci-resolve-mcp/node_modules/zod/v3/helpers/typeAliases.js', '8e609bb71c20b858c77f0e9f90bb1319db8477b13f9f965f1a1e18524bf50881'),
    ('vendor/davinci-resolve-mcp/node_modules/zod/v3/helpers/util.js', '906ef685e5853d496e293ee8f8a2bb8b1ed2d078a1bcdfedb2dfd61d75b6330c'),
    ('vendor/davinci-resolve-mcp/node_modules/zod/v3/locales/en.js', '51a6dcc5d4bd52a64da127c012c6c963395c1d9a343ad75d4a8eca662fc8b205'),
    ('vendor/davinci-resolve-mcp/node_modules/zod/v3/types.js', '9763a2938f0e7f983363ef4bf6530e7583e3f2d54f8a4a6684efad58febc6e8e'),
    ('vendor/davinci-resolve-mcp/node_modules/zstd-codec/index.js', '8b79ee7cdc070394e3251fe7881c531a3eaebc85a4942e5e4e39de4ee5ec3d71'),
    ('vendor/davinci-resolve-mcp/node_modules/zstd-codec/lib/constants.js', '92bc8916371ddf80adbf16ae8f3b117274d6b2213c3b633a6e4dde12618f8c79'),
    ('vendor/davinci-resolve-mcp/node_modules/zstd-codec/lib/helpers.js', '605c735d861d5449f49608220858ff3a7ac6961b5363b14d2eaf8818428d1c0a'),
    ('vendor/davinci-resolve-mcp/node_modules/zstd-codec/lib/module.js', '1b3813798f030bc1e8bd88c03152891c96a4de370b58df164e52531c83c0118a'),
    ('vendor/davinci-resolve-mcp/node_modules/zstd-codec/lib/zstd-codec-binding-wasm.js', '762753d10201fa54cd468924bf761583dc661d0ea11c59f722a051ac52653da9'),
    ('vendor/davinci-resolve-mcp/node_modules/zstd-codec/lib/zstd-codec-binding.js', 'abc1a38a63c292235707ca767783cf9c2f50d69b4a48a2ec2ec683e605018a0f'),
    ('vendor/davinci-resolve-mcp/node_modules/zstd-codec/lib/zstd-codec.js', '0d13f33586acce786b98be4472918246845bb3cdf53a9967b7ecc0bb15afddc5'),
    ('vendor/davinci-resolve-mcp/node_modules/zstd-codec/lib/zstd-stream.js', 'a123e12fb43d97213b0f48df52204b92429be1ad75ad425b396ad879378768f2'),
    ('vendor/davinci-resolve-mcp/node_modules/zstd-codec/package.json', '553a62392efa2a819be554947b54012d274cb40bbd7312b649069824f436cc8c'),
    ('vendor/davinci-resolve-mcp/package.json', '294406c96d7f0cea378b7f8ba50268e245dca99cdab5df2ffb7d086c191c468c'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/package.json', 'f80672f60c26110e9f48eac5f79400c07b0ac4bfa8fedc84d5f6e6e4b800fdb4'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/server/black-balance.mjs', 'f99271c4e7c8073b10fe9e198b3d2dfce6a298e3be0dfec5d94f4973c301865d'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/server/capabilities.mjs', '429df6b574c5e71f8c841294edb47386b583ef87ad31a5c851b77f3a2561e87b'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/server/cdl-io.mjs', '51f4017e48c377df902b482fa18ace3d77dd17b4ec52e713a051fc4835ea1227'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/server/contrast-normalize.mjs', 'e14412a7dca7321741a8fc4ef4bc12fc28d04c9436446f806f5e1aad8e3fe67c'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/server/db-patch.mjs', '21d822b509c7b7bda90fa92cdf9bef8765949af403c946423835a28e7a15e641'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/server/exposure-level.mjs', '1df825f189823725e9675ab6f44a5f5b7f8913e1dfd6f1a6582bf34d92ef81ae'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/server/extract-frames.mjs', '81084621184dbb340cf7d132fe0f7c1cf2aad0200a246e932dcacc252cab1189'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/server/gamut-legal.mjs', '77ebcf4e88c48c217fa25c6fea20c45b781d9ffbdec06dd1000224d69789bcac'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/server/grade-body-patch.mjs', '9006f91522df7d4d3adbfb9b01bc3a9bd40734d6d3b965ac541444968de7f604'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/server/grade-transfer.mjs', 'd37e6579c5e1cc94d36c29284920f1415a8ff9cba8c0abc8270ca163ba8ab7fd'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/server/group-grade-read.mjs', '0c949530b1489816a1344075d0c546300d743e7e531d5b22ac358daad35cd388'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/server/libs.mjs', '357125d697bb4ba665fb31e665cf515eff5928590c3cad047a7efd87132212cf'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/server/lut-apply.mjs', '2f2e53e22a8e9f41303342a1e6d0a8d000a69275c6f8eff93cbbf19088bcb8e0'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/server/match-to-reference.mjs', '3a2a7cb0cde55dccc18851745b3f6575e35782dc3765d2b96740ed4e52857cfe'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/server/node-provenance.mjs', '9e16429e775ff3cb79da40aa0fab4e8cefa98bf6538c92e76cf9623ca5249a10'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/server/saturation-match.mjs', 'afd4600895882dd51b94890b14bf5a40baf08fd36ef4541fa0e986699a73cf6a'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/server/scope-read.mjs', '770a5293914183fb6ce7c18b768ca5ce68991ae88c03980ace20857a9f87d948'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/server/season-look.mjs', '0cae4720801b4225f26b4cf20ec7cbf86d626dc63414ca6513b2ebc9dfce594f'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/server/shot-intent.mjs', '54ee7e19d3d281b5145dcd30945eef22bab7a0fd6bb6c35111fa26a59b13d6fb'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/server/shot-match.mjs', '0d43488252c23806651101a9372b634c63cb50ce2c5dac2c490cf89f8cb6f995'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/server/skin-match.mjs', '10b0ace0c1c090305ea6399bbba589189ebbb6dd37370b9c00df73fc9321e8bc'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/server/tone-curve-transfer.mjs', '1a6b01d24e48b22adfd5f4fa67e13e8bc49c260f46ffc838f8762ce3619ac9e6'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/server/tools/color_trace.mjs', '3a3359c358ab1b28404f569bf139156414fe5403902761b3d1ed02a1a2349106'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/server/tools/drx.mjs', '1001c98790ab0cd7d09cdf3eeeb41d15265fc86fa5a93f45e3aee6951aeaf912'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/server/tools/project_read.mjs', '89b58783b5e75ddac07707a577b4ce1fe992b0223ac2db382ec5af46e8c4db56'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/server/verify-grade.mjs', '5e131b60255153d92b6eafbe8863e57d6786682c3a3aaf187c3f64f407eb4fce'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/server/white-balance-match.mjs', '27637843eacf2fc81ad8f02198f4054eec0433565fe6dc8daabb6d85af11bdbc'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drp-format/keyed-dict.js', 'e0c7a819350e90f22758eceb843ac9c0a9885003f14fcfe1c428937788d6bfb9'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/__tests__/curves-roundtrip.test.js', '8e3b354b7b6573d2847c599d2d58f5418683f03f2f96268f9f049f44efc0f377'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/__tests__/hsl-curves-roundtrip.test.js', '0b341cd4a29f0b4b2b389fc0562ff444ab192700fcbfe651cecc7b91ee856585'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/__tests__/lut-refs-roundtrip.test.js', '9e63a3a42fe9df32d1aa0038724545dbf3ea06e2069437e226adc8b586d036c6'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/__tests__/matte-roundtrip.test.js', 'c8e1de0fe2cb7c3f2dd7e1ab9e9cf94c005ab15524037ddc471a49805354e28f'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/__tests__/ofx-roundtrip.test.js', '6e893e9195c62b9aa73adc3c2cfab9180c09d032110499077986e1bab1e62fd1'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/__tests__/ofx-slugs-discovery.test.js', '61f4b79f04e6f0d9cea6537b35901ce741c15ba2c7afc2f1b93187154267ea9b'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/__tests__/power-window-roundtrip.test.js', 'ce143b04a9b5e3d2fb17035346b710f8b11671fb45dca44af8ff0bccb6775b95'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/__tests__/qualifier-roundtrip.test.js', '5f39cadb62bcb3edde7bcae3d6a1b3607bd36d54bd7a27cbad8572f5487cb923'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/cdl-exporter.js', 'c2a65a337f45b6e04c7d2d1d89b40355c5e764f17317d07889b5eb983dd139b0'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/color-nlp-parser.js', '0bcecf31e5b9216b58431be251bbca3e233ea8f620096ab2644085df22464ed5'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/data/color-nlp-action-mappings.json', 'a0583e7a655f69ce8737e1a0b6d09077af171c508274376c6d52857948f0cb0a'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/drx-generator.js', '8032b0da29ffcaf53adc1d43c55667aa301396a858be2b55773feacc1b14d750'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/drx-merger.js', '2e453f9fe612f770e747eb3af4729ee9ebf4f0664069b5a466c5c3713b5c6c2d'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/drx-parser.js', '62a16c17ce98acf230eb0862de01c7f06c72fcea5ae8795c116eccebbe130466'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/extract-custom-curves.js', '507a9bd2b7d73f96cb00841fd7a65ceaa59cf9f094daf4a85df2a5e36981e0ea'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/extract-hsl-curves.js', '59961415ca8f8c4c44d6f98abb6979b192e9f0300dd42a8c2fe70ed4bec929ff'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/extract-lut-refs.js', '1ee2839d1bfb85a0ffec9acb38b02b235d0cf3864bbb3f75c8079d5eefac8ee2'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/extract-matte-finesse.js', 'a115e219c77cbeae3b00d15aa7b9fc97a5a33010db0d6f99d103a6c859910a8b'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/extract-ofx-params.js', 'f2c478d4a8cbad74320bd535ca5c9ec290638d368fb8762110015797175944c1'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/extract-power-window.js', '3c8e976320f6f93b6c94d2d58c0b504bc2e2c2aaedbef468399c140ef83a9f0f'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/extract-qualifier.js', '3686201789218adac80912a0a8bd865edbda864e65ad358708fdafb11e3e79dc'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/index.js', '467c60936fef73cc4ebf91f46ad76bf03823b690eb03fe4b506cb66ffdebf22b'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/node-layout.js', '58a0004c5290380bb9fe107fa1e9199c7168e77ef4ad4adac954b907a74e1fd0'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/resolved-drx-generator.js', '74012f063a70bff7803a8265c1d24102531f4e427e7f53b70f2934fcc51333ee'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/tool-resolver.js', '304804af4694406e79bf9e88b7895a4173a496da48b2001e2a8857ae71e3095d'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/training-examples.js', 'fdcfe620655dd13a2f00f75fd8faa529cbb243f4b14e4a44e3b953faf776f1cc'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/vocabulary-intents.js', '78db50085282c67e29034e06444efc8c97a4c3353ac35f6acf870ed37499c010'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-parameters/calibrated-ranges.json', 'f00f5c28452d27d86c7819a531feeee1454872671fd15a544a3dceddc040ec31'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-parameters/corrector-types.js', '2f112d3bbe6ffbc03415589b37d4be3749380d83dc489e7158530b2ba716ede1'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-parameters/index.js', '3e82c1623a1105df95b587d8dfe166a6c05dcf97e7611fb9d8fe85346225af8a'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-parameters/parameter-codec.js', 'f810cb61c229d7c435f828e7158d29056fe0b7fd5060877a3fc266f4b5fc393a'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-parameters/parameter-ids.js', '8104c12b2a8a1bc4934fbb42aac643da580080b9b1c17285438b9677ad6cc9f4'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-parameters/parameter-ranges.js', '0d97a5f362ee6412f7dbf24508282f25dde9784d332a21eb2dcdcd3b9bc12ef5'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-parameters/parameter-validator.js', 'f213c76fae7287bfcbd63d67b338b3eaa77beb93b222bc0f89d2f07d0aa5b706'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-parameters/resolvefx-registry.json', '0e800f20211be5c77ea3ff5007bc5d1c8b80774a053d2002ace2049bc4722b38'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-parameters/tool-registry.descriptor.js', '5088bc42c728e40e5fd613a999d607189e994413a20bee738d44ce18257d9550'),
    ('vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-parameters/tools/drx-analyzer.js', 'af29306b8da71db4f88bed3981b966f2e9ad155455beb3a553b02c94e8bd4dd4'),
)


COMPONENT_SCRIPTS = (
    ('scripts/native_grade_dci.mjs', '912c352952c6c3a2fc82864b8317c7f8d750f91aad6d78522e3059c195d0c76a'),
    ('scripts/native_grade_body.mjs', '93c11e90717efd4ec1ecc1fe046bb9c4e62fceee4ad8a1d84010c54c38b5fa82'),
    ('scripts/resolve_offline_drx.mjs', 'e6606384ad93f49c558466d36c128716d905a12ce5465941655ba9f35406e4ac'),
)


def _need(ok, message):
    if not ok:
        raise ValueError('DCI file comparison: ' + message)


def _identity(path):
    info=path.lstat()
    _need(stat.S_ISREG(info.st_mode) and info.st_uid==os.getuid() and info.st_nlink==1, 'file must be owned original regular input')
    return (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns,
        info.st_mode,info.st_uid,info.st_gid,info.st_nlink)


def _validate_path(path,workspace):
    _need(isinstance(path,Path) and path.is_absolute() and path.suffix.lower()=='.drx'
          and path.is_relative_to(workspace/'work'), 'input is outside workspace work')
    try:
        canonical=path.resolve(strict=True)
    except (OSError,RuntimeError) as error:
        raise ValueError('DCI file comparison: input is unavailable or noncanonical') from error
    _need(canonical==path, 'input is outside workspace work or noncanonical')


def _read(path, expected_sha, workspace):
    _validate_path(path,workspace)
    _need(type(expected_sha) is str and bool(SHA.fullmatch(expected_sha)), 'invalid input SHA')
    stamp=_identity(path)
    raw=_read_regular(path,MAX_FILE)
    _need(hashlib.sha256(raw).hexdigest()==expected_sha and _identity(path)==stamp, 'original file SHA or identity differs')
    return raw,stamp


def _projection_sha(value):
    remaining=2_000_000
    def visit(item,depth=0):
        nonlocal remaining
        remaining-=1
        _need(remaining>=0 and depth<=48, 'parsed projection exceeds structural bound')
        kind=type(item)
        if item is None or kind in (bool,int):return
        if kind is float:
            _need(math.isfinite(item), 'nonfinite projection');return
        if kind is str:
            _need(len(item)<=1024*1024, 'oversized projection string');return
        if kind is list:
            for child in item:visit(child,depth+1)
            return
        if kind is dict and all(type(k) is str for k in item):
            for child in item.values():visit(child,depth+1)
            return
        raise ValueError('DCI file comparison: projection is not exact JSON')
    _need(type(value) is dict, 'projection must be an object')
    visit(value)
    raw=json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=True,allow_nan=False).encode('ascii')
    _need(len(raw)<=32*1024*1024, 'projection output exceeds bound')
    return hashlib.sha256(raw).hexdigest()


def _codec_closure():
    root=Path(__file__).resolve().parent.parent
    stamps={}
    for relative,digest in CODEC_FILES:
        path=root/relative
        raw=_read_regular(path,4*1024*1024)
        _need(hashlib.sha256(raw).hexdigest()==digest, 'offline codec closure differs')
        info=path.lstat()
        stamps[relative]=(info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns,info.st_mode,info.st_nlink)
    digest=hashlib.sha256(json.dumps(CODEC_FILES,separators=(',',':')).encode()).hexdigest()
    return digest,stamps


def _freeze_context(value):
    digest=_projection_sha(value)
    frozen=json.loads(json.dumps(value,sort_keys=True,separators=(',',':'),ensure_ascii=True,allow_nan=False),object_pairs_hook=_object)
    _need(_projection_sha(frozen)==digest and _projection_sha(value)==digest, 'context changed while freezing')
    return frozen,digest


def _source_script_stamp(path):
    info=path.lstat()
    return (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns,info.st_mode,info.st_nlink)


def _stage_private_runtime(directory):
    source=Path(__file__).resolve().parent.parent
    script_stamps={}
    rows=list(CODEC_FILES)
    for relative,digest in COMPONENT_SCRIPTS:
        path=source/relative
        raw=_read_regular(path,4*1024*1024)
        _need(hashlib.sha256(raw).hexdigest()==digest, 'component source checksum differs')
        script_stamps[relative]=(digest,_source_script_stamp(path))
        rows.append((relative,digest))
    allowed={}
    for relative,digest in rows:
        _need(not Path(relative).is_absolute() and '..' not in Path(relative).parts, 'invalid runtime entry')
        allowed[relative]=digest
        raw=_read_regular(source/relative,4*1024*1024)
        _need(hashlib.sha256(raw).hexdigest()==digest, 'runtime source changed during staging')
        target=directory/relative
        target.parent.mkdir(parents=True,exist_ok=True)
        with target.open('xb') as stream:stream.write(raw)
        target.chmod(0o400)
    (directory/'package.json').write_text('{"type":"commonjs"}')
    (directory/'package.json').chmod(0o400)
    allowed['package.json']=hashlib.sha256(b'{"type":"commonjs"}').hexdigest()
    return script_stamps,allowed


def _private_runtime_inventory(runtime,allowed):
    files=set()
    directories={'.'}
    for relative in allowed:
        directories.update(str(p) for p in Path(relative).parents)
    actual_directories={'.'}
    for path in runtime.rglob('*'):
        _need(not path.is_symlink(), 'private runtime contains a symlink')
        relative=str(path.relative_to(runtime))
        if path.is_dir():actual_directories.add(relative)
        else:files.add(relative)
    _need(files==set(allowed) and actual_directories==directories, 'private runtime contains unapproved entries')
    directory_stamps={}
    for relative in sorted(directories):
        path=runtime if relative=='.' else runtime/relative
        info=path.lstat()
        _need(stat.S_ISDIR(info.st_mode) and info.st_uid==os.getuid(), 'private directory identity differs')
        directory_stamps[relative]=(info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns,info.st_ctime_ns,info.st_mode,info.st_uid,info.st_gid,info.st_nlink)
    stamps={}
    for relative,digest in allowed.items():
        path=runtime/relative
        raw=_read_regular(path,MAX_FILE)
        stamp=_identity(path)
        _need(hashlib.sha256(raw).hexdigest()==digest and stat.S_IMODE(stamp[5])==0o400,
              'private runtime content or permissions changed')
        stamps[relative]=stamp
    return {'files':stamps,'directories':directory_stamps}


def _check_source_scripts(stamps):
    source=Path(__file__).resolve().parent.parent
    for relative,(digest,stamp) in stamps.items():
        path=source/relative
        _need(hashlib.sha256(_read_regular(path,4*1024*1024)).hexdigest()==digest
              and _source_script_stamp(path)==stamp, 'component code changed during comparison')


def _approved_bodies(raw):
    root=_native_xml(raw)
    _need(root.tag=='Gallery::GyStill' and len(list(root.iter('Body')))==2, 'approved body coverage differs')
    bodies=[]
    for name in ('pClipFullVer','pTrackVer'):
        wrappers=root.findall(name)
        _need(len(wrappers)==1 and len(wrappers[0])==1 and wrappers[0][0].tag=='ListMgt::LmVersion', 'ambiguous approved version')
        nodes=wrappers[0][0].findall('Body')
        _need(len(nodes)==1 and not nodes[0].attrib and not len(nodes[0]), 'ambiguous approved body')
        text=re.sub(r'\s','',nodes[0].text or '')
        _need(bool(re.fullmatch(r'(?:80|81)(?:[a-fA-F0-9]{2})+',text)), 'invalid approved body')
        bodies.append(text)
    return bodies


BOOTSTRAP_PREFIX = r"""import fs from 'node:fs';
import crypto from 'node:crypto';
import {registerHooks} from 'node:module';
import {fileURLToPath,pathToFileURL} from 'node:url';
const expected=new Map(Object.entries("""
BOOTSTRAP_SUFFIX = r"""));
function permitted(url){
 if(url.startsWith('node:'))return true;
 if(!url.startsWith('file:'))throw Error('Unapproved module URL');
 const p=fileURLToPath(url);
 if(!expected.has(p))throw Error('Unapproved module path');
 return false;
}
registerHooks({
 resolve(specifier,context,nextResolve){
  const result=nextResolve(specifier,context);permitted(result.url);return result;
 },
 load(url,context,nextLoad){
  if(permitted(url))return nextLoad(url,context);
  // Return exactly the bytes we hash, never ask a later read to retrieve code
  // from this pathname again. This closes a reversible directory swap too.
  const raw=fs.readFileSync(fileURLToPath(url));
  if(crypto.createHash('sha256').update(raw).digest('hex')!==expected.get(fileURLToPath(url)))
   throw Error('Unapproved module bytes');
  const result=nextLoad(url,context);
  return {...result,source:raw,shortCircuit:true};
 }
});
await import(pathToFileURL(process.argv[1]).href);
"""


def _run(node, script, payload, maximum, *, runtime_manifest):
    raw=json.dumps(payload,separators=(',',':'),ensure_ascii=False,allow_nan=False).encode('utf-8')
    _need(len(raw)<=8*1024*1024, 'request exceeds bound')
    env={k:v for k,v in os.environ.items() if not k.startswith('NODE_') or k=='NODE_ENV'}
    runtime=script.parent.parent
    code={str(runtime/name):digest for name,digest in runtime_manifest.items()
          if Path(name).suffix in ('.js','.mjs','.cjs','.json')}
    bootstrap=BOOTSTRAP_PREFIX+json.dumps(code,separators=(',',':'),ensure_ascii=True)+BOOTSTRAP_SUFFIX
    result=subprocess.run([node,'--permission',f'--allow-fs-read={runtime}/','--no-global-search-paths',
        '--input-type=module','-e',bootstrap,str(script)],
        input=raw,capture_output=True,timeout=30,env=env,cwd=runtime)
    _need(result.returncode==0 and len(result.stdout)<=maximum, 'fixed offline helper failed')
    return json.loads(result.stdout,object_pairs_hook=_object,
        parse_constant=lambda text: (_ for _ in ()).throw(ValueError('nonfinite helper JSON')))


def verify_dci_export_files(workspace, *, native_path, native_sha256, template_path, template_sha256,
        expected_context, capture_ticks, source_fields, parsed_native):
    """Compare pinned originals without trusting caller-provided projections.

    The independent codec parses a byte-identical, private temporary copy so
    concurrent pathname changes cannot substitute another parse input. Original
    files are re-read and their full identities checked before returning.
    """
    workspace=Path(workspace)
    _need(workspace.is_absolute() and workspace.resolve(strict=True)==workspace, 'workspace must be canonical')
    native_path,template_path=Path(native_path),Path(template_path)
    for path in (native_path,template_path):_validate_path(path,workspace)
    for digest in (native_sha256,template_sha256):
        _need(type(digest) is str and bool(SHA.fullmatch(digest)), 'invalid input SHA')
    _need(native_path!=template_path, 'native and approved roles share one path')
    context_input={'xml_context':expected_context,'capture_ticks':capture_ticks,'source_fields':source_fields}
    frozen_context,context_sha=_freeze_context(context_input)
    projection_sha=_projection_sha(parsed_native)
    native,native_stamp=_read(native_path,native_sha256,workspace)
    approved,approved_stamp=_read(template_path,template_sha256,workspace)
    xml=inspect_dci_gallery_xml(native,frozen_context['xml_context'])
    approved_primary,approved_track=_approved_bodies(approved)
    codec_sha,codec_stamps=_codec_closure()
    node=shutil.which('node')
    _need(node is not None, 'configured local Node is unavailable')
    payload={'native_primary':xml['primary_body'],'native_track':xml['track_body'],
        'approved_primary':approved_primary,'approved_track':approved_track,
        'basis':{'source_resolution':'4096x2160','timeline_dimensions':[1920,1080]},
        'capture_ticks':frozen_context['capture_ticks'],'gallery_fields':xml['gallery_fields'],
        'source_fields':frozen_context['source_fields'],'clip_thumbnails':xml['clip_thumbnails']}
    with tempfile.TemporaryDirectory(prefix='montage-dci-runtime-') as temporary:
        runtime=Path(temporary).resolve()
        script_stamps,allowed=_stage_private_runtime(runtime)
        private_stamps=_private_runtime_inventory(runtime,allowed)
        result=_run(node,runtime/'scripts/native_grade_dci.mjs',payload,4*1024*1024,runtime_manifest=allowed)
        _need(_private_runtime_inventory(runtime,allowed)==private_stamps, 'private runtime changed during component check')
        _need(type(result) is dict and set(result)=={'primary_matches','track_matches','gallery_fields_match','thumbnails'}, 'invalid component response')
        _need(all(result[k] is True for k in ('primary_matches','track_matches','gallery_fields_match')), 'grade or metadata differs')
        thumbs=result['thumbnails']
        _need(type(thumbs) is dict and set(thumbs)=={'records','wire_sha256','schema_verified','unknown_fields_ignored','preview_content_reviewed','write_authorized','picture_approved'}
              and type(thumbs.get('wire_sha256')) is str and bool(SHA.fullmatch(thumbs['wire_sha256']))
              and thumbs.get('schema_verified') is True
              and thumbs.get('unknown_fields_ignored') is False and thumbs.get('write_authorized') is False
              and thumbs.get('picture_approved') is False and type(thumbs.get('records')) is list
              and len(thumbs['records'])==3, 'thumbnail coverage or response differs')
        previews=[]
        for record in thumbs['records']:
            _need(type(record) is dict and set(record)=={'node_id','preview_id','width','height','jpeg_hex','jpeg_sha256','jpeg_format_verified'}
                  and record.get('jpeg_format_verified') is False
                  and record.get('width')==184 and record.get('height')==92
                  and all(type(record.get(k)) is str for k in ('node_id','preview_id','jpeg_hex','jpeg_sha256')), 'unexpected preview proof')
            proof=verify_dci_preview_jpeg(bytes.fromhex(record['jpeg_hex']),(184,92))
            _need(proof['sha256']==record['jpeg_sha256'], 'preview SHA differs')
            previews.append({'node_id':record['node_id'],'preview_id':record['preview_id'],**proof})
        copy=runtime/'original-bytes.drx'
        with copy.open('xb') as stream:
            stream.write(native);stream.flush();os.fsync(stream.fileno())
        copy.chmod(0o400)
        copy_stamp=_identity(copy)
        allowed['original-bytes.drx']=native_sha256
        private_stamps=_private_runtime_inventory(runtime,allowed)
        reparsed=_run(node,runtime/'scripts/resolve_offline_drx.mjs',
            {'action':'parse','args':{'drxPath':str(copy)}},32*1024*1024,runtime_manifest=allowed)
        _need(_private_runtime_inventory(runtime,allowed)==private_stamps, 'private runtime changed during independent parse')
        _need(_projection_sha(reparsed)==projection_sha, 'caller projection differs from original bytes')
        _need(hashlib.sha256(_read_regular(copy,MAX_FILE)).hexdigest()==native_sha256
              and _identity(copy)==copy_stamp, 'private parse copy changed')
        _check_source_scripts(script_stamps)
    for path,digest,stamp in ((native_path,native_sha256,native_stamp),(template_path,template_sha256,approved_stamp)):
        _need(hashlib.sha256(_read_regular(path,MAX_FILE)).hexdigest()==digest and _identity(path)==stamp, 'input changed during comparison')
    codec_after,codec_stamps_after=_codec_closure()
    _need(codec_after==codec_sha and codec_stamps_after==codec_stamps, 'offline codec changed during comparison')
    _need(_projection_sha(parsed_native)==projection_sha and _projection_sha(context_input)==context_sha, 'caller context or projection changed during comparison')
    return {'format':'montage-dci-native-file-comparison-1','native_sha256':native_sha256,
        'template_sha256':template_sha256,'parsed_projection_sha256':projection_sha,'context_sha256':context_sha,
        'offline_codec_closure_sha256':codec_sha,
        'file_comparison_verified':True,'parsed_projection_matches':True,'private_runtime_closed':True,
        'xml_unknown_fields_ignored':False,'wire_unknown_fields_ignored':False,
        'previews':previews,'original_files_unchanged':True,'live_context_verified':False,
        'native_provenance_verified':False,'write_authorized':False,'picture_approved':False}
