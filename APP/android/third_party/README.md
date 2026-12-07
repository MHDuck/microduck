# 内置中文离线语音

首次从 Git 构建时，`../build-apk.ps1` 会调用 `../restore-dependencies.ps1`，校验下述四个归档的 SHA-256 并展开模型及测试用 JAR。已有归档可离线复用。

0.1.11 增加英文模型，界面选择中文或 English。按住时仅采集 PCM，松开后识别完整录音；不会只取停顿前的第一条口令。内存中一次仅保留当前语言的模型。

英文模型官方来源：https://alphacephei.com/vosk/models/vosk-model-small-en-us-0.15.zip 。SHA256：`30f26242c4eb449f948e42cb302dd7a686cb29a3423a8367f99ff41780942498`。Apache 2.0；解压至 `../app/src/main/assets/speech-model-en/`，原包保存在本目录。运行时缓存于应用私有 files/speech-model-en-us-0.15。

0.1.10 使用 Vosk，在 APP 自有 AudioRecord 中采集 16 kHz 单声道 PCM；模型随 APK 分发，不调用 Android SpeechRecognizer/语音助手，不上传录音。

| 文件 | 官方来源 | SHA256 |
|---|---|---|
| vosk-android-0.3.75.aar | https://repo.maven.apache.org/maven2/com/alphacephei/vosk-android/0.3.75/vosk-android-0.3.75.aar | ab2f8b91ac8051561aa325546b35fed9a68b36b8121bac5c6fb927525c4adfad |
| jna-5.18.1.aar | https://repo.maven.apache.org/maven2/net/java/dev/jna/jna/5.18.1/jna-5.18.1.aar | 7f053e3ec99e14dd71259c82c1c8a02738d64a13c31226b2acc170f3060951e0 |
| vosk-model-small-cn-0.22.zip | https://alphacephei.com/vosk/models/vosk-model-small-cn-0.22.zip | 3af8b0e7e0f835ae9d414ce5df580237a3cfb08d586c9fbbb0f7ff29ad5b14ba |

上述文件均已下载到本目录。模型 ZIP 顶层目录的内容放在 `../app/src/main/assets/speech-model-cn/`；两个 AAR 的 classes.jar 分别解压到本目录对应同名子目录，供本机编译测试使用。构建脚本直接读取 AAR 并校验其 SHA256，将 Java 类和四种 ABI 的 JNI 库打包；Gradle 也使用本地 AAR。

模型官方说明及许可证：https://alphacephei.com/vosk/models （中文小模型 0.22，Apache 2.0）。Vosk 使用 Apache 2.0；JNA 可选择 Apache 2.0 或 LGPL，本应用按 Apache 2.0 使用。原许可证和说明同时随 APK 存放在 assets/licenses/。未修改第三方二进制和模型。

预编译 JNI 中还含有原生依赖，不能仅用外层 Vosk / JNA 的许可证代替。`libjnidispatch.so` 包含 libffi；`libvosk.so` 包含 OpenBLAS / CLAPACK / libf2c / Kaldi / OpenFST。[Vosk 官方 Android 构建脚本](https://github.com/alphacep/vosk-api/blob/master/android/lib/build-vosk.sh)固定 OpenBLAS `v0.3.20`、CLAPACK `v3.2.1`，并使用下列 Kaldi / OpenFST 仓库；这两个仓库在上游脚本中没有固定 commit，因此这里保留其原仓库 / 分支标识，不虚构更具体的发布版本。

以下原版许可文本已逐字节下载至 `../app/src/main/assets/licenses/`，随 APK 分发；`NOTICE.txt` 列出各依赖与对应文件。只收录许可与版权声明，不包含依赖源代码或其它文档。

| APK 中的许可文件 | 原版来源 |
|---|---|
| libffi.txt | https://raw.githubusercontent.com/java-native-access/jna/5.18.1/native/libffi/LICENSE |
| OpenBLAS.txt | https://raw.githubusercontent.com/OpenMathLib/OpenBLAS/v0.3.20/LICENSE |
| CLAPACK.txt | https://raw.githubusercontent.com/alphacep/clapack/v3.2.1/COPYING |
| libf2c.txt | https://raw.githubusercontent.com/alphacep/clapack/v3.2.1/F2CLIBS/libf2c/Notice |
| Kaldi.txt | https://raw.githubusercontent.com/alphacep/kaldi/vosk-android/COPYING |
| OpenFST.txt | https://raw.githubusercontent.com/alphacep/openfst/master/COPYING |

首次识别在后台将模型复制到应用私有 files/speech-model-cn-0.22，完成后写入版本标记；取消或中断复制时下次重做。识别器采用完整词表，APP 只接受指令表中完整匹配的最终文字，避免强制限定词表把其它话硬匹配成运动命令。
