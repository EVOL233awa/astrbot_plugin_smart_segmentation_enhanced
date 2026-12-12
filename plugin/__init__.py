"""插件运行时子包：设置解析、预处理分段、补发引擎与切分编排。

原 main.py 单一巨型类按职责拆分为四个 Mixin 模块，组合关系与实例状态
的初始化仍集中在 main.SmartSegmentationPlugin：

- ``settings``：配置读取、清洗与 segmenter 迁移；
- ``prepared_store``：预处理分段的事件直取、对齐自愈与本地兜底；
- ``follow_up``：补发引擎、会话串行锁、后台任务追踪与打断历史回写；
- ``orchestrator``：LLM 切分编排、锚点路径与 provider 解析。

各 Mixin 通过类级注解声明自己读写的实例属性：多数状态在 main 的
``__init__`` 初始化，运行期状态（如补发任务句柄）由所属 Mixin 自行维护。
``settings`` 是各 Mixin 共享的配置类型模块，其余子模块彼此不导入，
依赖方向指向 ``segmentation/`` 逻辑包；本 ``__init__`` 只存放跨模块共享的
常量，不导入子模块，避免循环依赖。
"""
from __future__ import annotations

_PENDING_FOLLOW_UP_TTL_SECONDS = 60.0
_PENDING_REAPER_INTERVAL_SECONDS = 5.0
# 会话串行锁最长等待与单条补发发送超时：任一环挂死都不能让该会话永久排队。
_SESSION_LOCK_TIMEOUT_SECONDS = 60.0
_FOLLOW_UP_SEND_TIMEOUT_SECONDS = 60.0
# 首段迟迟没发出时，未消费 pending 占着的会话锁在这么久后让给新回复；
# 队列本身仍保留到硬 TTL，不丢已切好的补发分段。
_PENDING_LOCK_STALE_SECONDS = 5.0
_PENDING_EXTRA_KEY = "smart_segmentation_pending_id"
_PREPARED_EXTRA_KEY = "smart_segmentation_prepared_segments"
# 事件 extra 丢失时按会话兜底取回的最近一份预分段，超过这个时长即作废。
_PREPARED_SLOT_TTL_SECONDS = 60.0
# 本事件对应的入站序号：用于判断回复登记补发时是否已有更新的消息到达。
_INBOUND_SEQ_EXTRA_KEY = "smart_segmentation_inbound_seq"
