# JavUID

<p align="center">
  <a href="ICON.png">
    <img src="ICON.png" width="162" height="162" alt="CalabiyauUID">
  </a>
</p>
<h1 align="center">JavUID 0.1.0</h1>
<h4 align="center">基于 gsuid_core 的搜车/验车/解析插件</h4>

<p align="center">
  <a href="https://www.python.org/" target="_blank"><img src="https://img.shields.io/badge/Python-3.12+-blue" alt="Python 3.12+"></a>
  <a href="https://github.com/Genshin-bots/gsuid_core" target="_blank"><img src="https://img.shields.io/badge/gsuid_core-0.12.2+-orange" alt="gsuid_core 0.12.2+"></a>
</p>

<div align="center">
  <a href="https://docs.sayu-bot.com/" target="_blank">安装文档</a> &nbsp; · &nbsp;
  <a href="https://github.com/Genshin-bots/gsuid_core" target="_blank">gsuid_core</a>
</div>

## 丨安装提醒

> **注意：该插件为 [早柚核心(gsuid_core)](https://github.com/Genshin-bots/gsuid_core) 的扩展，具体安装方式可参考上方安装文档**
>
> 此类插件不会上架 GsCore 官方商店，请自行在插件商店右上角通过 URL 安装本插件！
>
> 🚧 项目快速迭代中，有漏洞可提issue或pr 🚧

> [!TIP]
> 以图搜车功能需要纯净的住宅IP，否则会被 WhosTv 的 Cloudflare 人机验证拦截！这并非插件侧原因，可尝试配置代理。

## 丨命令列表

- 插件因功能较少，懒得写帮助菜单了，命令都在这下面

| 命令 | 说明 |
|------|:------:|
| `jav登录` | 登录 JavDB 账号 |
| `javpp登录` / `javpp状态` / `javpp刷新` / `javpp登出` | 扫码登录与管理 PikPak 账号 |
| `javgy登录` / `javgy状态` / `javgy刷新` / `javgy登出` | 扫码登录与管理光鸭云盘账号 |
| `jav搜车` / `jav搜索` | 根据番号搜索磁力链接 |
| `jav搜图` | 根据提交的图片以图搜图获取番号 |
| `jav磁力解析` / `javcl解析` | 附带磁力链接，使用当前配置渠道解析并返回文件目录或直链 |
| `jav磁力获取` / `javcl获取 1 2` | 获取磁力文件目录中指定编号的文件直链/在线观看地址 |
| `jav磁力目录` / `javcl目录` | 查看或翻页当前磁力解析文件目录 |
| `jav磁力清理` / `javcl清理` | 删除当前磁力解析产生的云端临时目录 |



## 丨其他

- 本项目仅供学习使用，请勿用于商业用途
- [GPL-3.0 License](LICENSE)

## 致谢
| 贡献者 | 引用 |
|:------:|:------:|
| [Wuyi 无疑](https://github.com/KimigaiiWuyi) | 框架作者 |
| [gsuid_core](https://github.com/Genshin-bots/gsuid_core) | 插件依赖框架 |
