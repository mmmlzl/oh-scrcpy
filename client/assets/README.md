# uitest agent 资产

- 文件：`hmdriver2_uitest_agent_v1.1.0.so`
- 大小：149686 字节
- MD5：`24c91422ff166c44201295a7b42b97b2`
- 来源：hmdriver2 项目（https://github.com/codematrixer/hmdriver2）的 uitest agent，原项目采用 MIT 许可，许可全文见同目录 `LICENSE-hmdriver2.txt`。
- 用途：替换手机上的 `/data/local/tmp/agent.so` 后，`uitest start-daemon singleness` 会在设备 8012 端口提供 Hypium JSON RPC 接口。该协议不是华为官方开放协议，设备系统更新后可能失效；运行时若不可用会回退 one-shot 注入。
- 运行时会先把手机上原有的 agent 备份到 `/data/local/tmp/agent.so.ohsc_bak`，并且不会覆盖已有的非本资产备份。
