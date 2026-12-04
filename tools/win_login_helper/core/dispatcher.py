from __future__ import annotations

from typing import Any
from .client import ChatGPT2APIClient


class MultiServerDispatcher:
    """多 ChatGPT2API 服务器调度分发器。

    支持策略：
    - round_robin: 平均/轮流导入到各个启用的服务器节点；
    - single: 全部导入到指定的单个服务器。
    """

    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.strategy = str(config.get("import_strategy") or "round_robin").strip().lower()
        self.target_server_name = str(config.get("target_server") or "").strip()
        self.clients: list[ChatGPT2APIClient] = []
        self.online_clients: list[ChatGPT2APIClient] | None = None
        self._rr_index = 0

        raw_servers = config.get("servers") or []
        for s in raw_servers:
            if s.get("enabled", True):
                self.clients.append(
                    ChatGPT2APIClient(
                        name=str(s.get("name") or s.get("url")),
                        url=str(s.get("url") or ""),
                        auth_key=str(s.get("auth_key") or ""),
                        target_group_id=s.get("target_group_id"),
                    )
                )

    def has_servers(self) -> bool:
        return len(self.clients) > 0

    def active_clients(self) -> list[ChatGPT2APIClient]:
        """返回参与当前调度的服务器列表（若已执行连通性检测，仅保留在线且鉴权通过的节点）。"""
        if self.online_clients is not None:
            return self.online_clients
        return self.clients

    def test_all_servers(self) -> list[tuple[ChatGPT2APIClient, bool, str]]:
        """测试所有配置的服务器连通性并更新在线节点列表。"""
        results = []
        online: list[ChatGPT2APIClient] = []
        for client in self.clients:
            ok, msg = client.test_connection()
            if ok:
                online.append(client)
            results.append((client, ok, msg))
        self.online_clients = online
        return results

    def fetch_all_existing_emails(self) -> dict[str, set[str]]:
        """获取各服务器中已有的账号邮箱列表，返回字典 {server_name: set_of_emails}。"""
        existing_map: dict[str, set[str]] = {}
        for client in self.active_clients():
            existing_map[client.name] = client.fetch_existing_emails()
        return existing_map

    def get_global_existing_accounts_with_errors(self) -> tuple[dict[str, dict[str, Any]], list[str]]:
        """获取所有可用服务器已有账号的聚合映射与拉取失败节点列表。"""
        combined: dict[str, dict[str, Any]] = {}
        errors: list[str] = []
        for client in self.active_clients():
            server_map, err = client.fetch_existing_accounts_result()
            if err:
                errors.append(f"{client.name}: {err}")
            for em, info in server_map.items():
                if em not in combined:
                    combined[em] = info
                else:
                    # 若在任一服务器中已拥有有效 RT，以有效 RT 为准
                    if info.get("can_refresh") or info.get("refresh_token_status") == "valid":
                        combined[em] = info
        return combined, errors

    def get_global_existing_accounts_map(self) -> dict[str, dict[str, Any]]:
        """获取所有可用服务器已有账号的聚合映射 {email_lowercase: summary_dict}。"""
        combined, _ = self.get_global_existing_accounts_with_errors()
        return combined

    def get_global_existing_emails(self) -> set[str]:
        """获取所有可用服务器已有账号的并集，用于全局查重。"""
        return set(self.get_global_existing_accounts_map().keys())

    def pick_next_server(self) -> ChatGPT2APIClient:
        """根据策略选择本次要导入的目标服务器。"""
        pool = self.active_clients()
        if not pool:
            raise RuntimeError("没有可用且鉴权通过的 ChatGPT2API 服务器节点")

        # 策略一：指定单一目标服务器
        if self.strategy == "single":
            if self.target_server_name:
                for c in pool:
                    if c.name == self.target_server_name:
                        return c
                raise RuntimeError(f"指定的目标服务器 [{self.target_server_name}] 当前离线或未启用")
            return pool[0]

        # 策略二：均匀轮询 (Round-Robin)
        chosen = pool[self._rr_index % len(pool)]
        self._rr_index += 1
        return chosen
