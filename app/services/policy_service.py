import asyncio
import logging
import random
from dataclasses import asdict
from typing import Any
from uuid import UUID, uuid4

from app.data_access.client_data_access import ClientRepository
from app.data_access.policy_data_access import PolicyRepository
from app.db.postgres.models.policy import Policy as PolicyModel
from app.policies.algorithm_config import (
    FixedWindowConfig,
    LeakyBucketConfig,
    SlidingWindowConfig,
    TokenBucketConfig,
)
from app.policies.policy import (
    IdentityTypes,
    Policy,
    QuotaScope,
    RateLimitAlgorithms,
    Resources,
)
from app.schemas.policy import PolicyCreate
from app.services.poilicy_cache import PolicyCache
from redis.exceptions import RedisError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)


class PolicyService:
    def __init__(
        self,
        policy: PolicyRepository,
        client: ClientRepository,
        policy_cache: PolicyCache,
    ):
        self.policy = policy
        self.client = client
        self.policy_cache = policy_cache

    def build_algorithm_config(
        self,
        algorithm: RateLimitAlgorithms | str,
        config: dict[str, Any],
    ) -> FixedWindowConfig | SlidingWindowConfig | TokenBucketConfig | LeakyBucketConfig:
        if isinstance(algorithm, str):
            algorithm = RateLimitAlgorithms(algorithm)

        if algorithm == RateLimitAlgorithms.FIXED_WINDOW:
            return FixedWindowConfig(**config)

        elif algorithm == RateLimitAlgorithms.SLIDING_WINDOW_LOG:
            return SlidingWindowConfig(**config)

        elif algorithm == RateLimitAlgorithms.TOKEN_BUCKET:
            return TokenBucketConfig(**config)

        elif algorithm == RateLimitAlgorithms.LEAKY_BUCKET:
            return LeakyBucketConfig(**config)

        raise ValueError("Unsupported rate-limiting algorithm")

    def generate_policy_identifier(self, resource: str) -> str:
        return f"{resource}-{uuid4()}"

    async def create_policy(
        self,
        session: AsyncSession,
        payload: PolicyCreate,
    ) -> PolicyModel:
        # 1. Verify that the client exists.
        client = await self.client.get_by_id(
            session=session,
            client_id=payload.client_id,
        )

        if client is None or not client.is_active:
            raise LookupError("Active client not found")

        # 2. Validate/build algorithm configuration.
        algorithm_config = self.build_algorithm_config(
            algorithm=payload.algorithm,
            config=payload.algorithm_config,
        )

        # 3. Generate a unique policy identifier.
        identifier = self.generate_policy_identifier(payload.resource.value)

        try:
            # 4. Insert policy.
            policy = await self.policy.create(
                session=session,
                identifier=identifier,
                client_id=payload.client_id,
                resource=payload.resource.value,
                route=payload.route,
                algorithm=payload.algorithm.value,
                algorithm_config=asdict(algorithm_config),
                identity_type=payload.identity_type.value,
                quota_scope=payload.quota_scope.value,
                name=payload.name,
                method=payload.method,
            )

            # 5. Commit transaction.
            await session.commit()

            return policy

        except IntegrityError as exc:
            await session.rollback()
            raise ValueError("Policy could not be created due to a database constraint") from exc

        except Exception:
            await session.rollback()
            raise

    async def get_policy(
        self,
        session: AsyncSession,
        policy_id: UUID,
    ) -> PolicyModel:
        policy = await self.policy.get_by_id(
            session=session,
            policy_id=policy_id,
        )

        if policy is None:
            raise LookupError("Policy not found")

        return policy

    async def get_policy_by_identifier(
        self,
        session: AsyncSession,
        identifier: str,
    ) -> PolicyModel:
        policy = await self.policy.get_by_identifier(
            session=session,
            identifier=identifier,
        )

        if policy is None:
            raise LookupError("Policy not found")

        return policy

    async def get_client_policies(
        self,
        session: AsyncSession,
        client_id: UUID,
    ) -> list[PolicyModel]:
        client = await self.client.get_by_id(
            session=session,
            client_id=client_id,
        )

        if client is None:
            raise LookupError("Client not found")

        return await self.policy.get_client_specific_policies(
            session=session,
            client_id=client_id,
        )

    async def get_all_policies(
        self,
        session: AsyncSession,
    ) -> list[PolicyModel]:
        return await self.policy.get_all_policies(
            session=session,
        )

    async def update_policy(
        self,
        session: AsyncSession,
        policy_id: UUID,
        updates: dict[str, Any],
    ) -> PolicyModel:
        policy = await self.get_policy(
            session=session,
            policy_id=policy_id,
        )

        allowed_fields = {
            "name",
            "resource",
            "route",
            "algorithm",
            "algorithm_config",
            "identity_type",
            "quota_scope",
            "is_active",
        }

        invalid_fields = set(updates) - allowed_fields

        if invalid_fields:
            raise ValueError(f"Unsupported policy fields: {', '.join(sorted(invalid_fields))}")

        if not updates:
            raise ValueError("At least one field must be provided")

        # Prepare the final algorithm/configuration combination.
        algorithm = updates.get("algorithm", policy.algorithm)
        config = updates.get(
            "algorithm_config",
            policy.algorithm_config,
        )

        if hasattr(algorithm, "value"):
            algorithm = algorithm.value

        # Validate configuration against the final algorithm.
        algorithm_config = self.build_algorithm_config(
            algorithm=algorithm,
            config=config,
        )

        # Convert Enum values into strings for database storage.
        normalized_updates = {}

        for field, value in updates.items():
            if hasattr(value, "value"):
                value = value.value

            normalized_updates[field] = value

        normalized_updates["algorithm"] = algorithm
        normalized_updates["algorithm_config"] = asdict(algorithm_config)

        try:
            updated_policy = await self.policy.update(
                session=session,
                policy=policy,
                updates=normalized_updates,
            )

            await session.commit()

            return updated_policy

        except IntegrityError as exc:
            await session.rollback()
            raise ValueError("Policy could not be updated due to a database constraint") from exc

        except Exception:
            await session.rollback()
            raise

    async def delete_policy(
        self,
        session: AsyncSession,
        policy_id: UUID,
    ) -> None:
        policy = await self.get_policy(
            session=session,
            policy_id=policy_id,
        )

        try:
            await self.policy.delete(
                session=session,
                policy=policy,
            )

            await session.commit()

        except Exception:
            await session.rollback()
            raise

    async def get_matching_policy(
        self,
        session: AsyncSession,
        resource: Resources,
        route: str,
        identity_type: IdentityTypes,
        client_id: UUID,
        method: str,
    ) -> Policy | None:
        cache_key = self.policy_cache.build_key(
            client_id=client_id,
            identity_type=identity_type,
            method=method.lower(),
            resource=resource,
            route=route,
        )

        cache_data = await self.policy_cache.get(key=cache_key)

        if cache_data is not None:
            return cache_data

        # unique lock ownership token for each contender
        lock_token = uuid4().hex

        wait_timeout = 3.0
        pool_interval = 0.05
        deadline = asyncio.get_running_loop().time() + wait_timeout

        while True:
            cache_data = await self.policy_cache.get(key=cache_key)

            if cache_data is not None:
                return cache_data

            # attempt to become leader
            lock_accquired = await self.policy_cache.acquire_lock(
                cache_key=cache_key, token=lock_token
            )

            if lock_accquired:
                try:
                    # double check after acquiring lock becoz another worker may have
                    # populated the cache
                    cache_data = await self.policy_cache.get(key=cache_key)

                    if cache_data is not None:
                        return cache_data

                    policy_result = await self.policy.get_matching_policy_candidates(
                        session=session,
                        identity_type=identity_type,
                        route=route,
                        resource=resource,
                        client_id=client_id,
                        method=method.lower(),
                    )

                    if not policy_result:
                        return None

                    selected_policy = None
                    best_priority = float("inf")
                    best_count = 0

                    for policy in policy_result:
                        if policy.route == route and policy.method == method:
                            priority = 1
                        elif policy.route == "*" and policy.method == method:
                            priority = 2
                        elif policy.route == route and policy.method == "*":
                            priority = 3
                        elif policy.route == "*" and policy.method == "*":
                            priority = 4
                        else:
                            continue

                        if priority < best_priority:
                            selected_policy = policy
                            best_priority = priority
                            best_count = 1

                        elif priority == best_priority:
                            best_count += 1

                    if best_count > 1:
                        raise ValueError("Multiple exact policies match the request")

                    if selected_policy is None:
                        return None

                    domain_policy = self._convert_to_domain_policy(selected_policy)

                    # set cache
                    await self.policy_cache.set(
                        policy=domain_policy,
                        key=cache_key,
                    )
                    return domain_policy
                finally:
                    # release lock if this worker still owns one
                    try:
                        await self.policy_cache.release_lock(cache_key=cache_key, token=lock_token)
                    except RedisError:
                        logger.exception(
                            "Failed to release policy cache lock",
                            extra={"cache_key": cache_key},
                        )

            # lock is accquired by anotehr worker, wait briefy and check again
            remaining_time = deadline - asyncio.get_running_loop().time()

            if remaining_time <= 0:
                logger.warning(
                    "Timeout waiting for policy cache polpulation",
                    extra={"cache_key": cache_key},
                )
                raise TimeoutError("Timed out waiting for policy cache population")

            sleep_duration = min(random.uniform(pool_interval, pool_interval * 2), remaining_time)

            await asyncio.sleep(sleep_duration)

    @staticmethod
    def _convert_to_domain_policy(
        policy_record: PolicyModel,
    ) -> Policy:
        algorithm = RateLimitAlgorithms(policy_record.algorithm)
        identity_type = IdentityTypes(policy_record.identity_type)
        resource = Resources(policy_record.resource)
        quota_scope = QuotaScope(policy_record.quota_scope)

        algorithm_config: (
            FixedWindowConfig | SlidingWindowConfig | TokenBucketConfig | LeakyBucketConfig
        )

        if algorithm == RateLimitAlgorithms.FIXED_WINDOW:
            algorithm_config = FixedWindowConfig(**policy_record.algorithm_config)

        elif algorithm == RateLimitAlgorithms.SLIDING_WINDOW_LOG:
            algorithm_config = SlidingWindowConfig(**policy_record.algorithm_config)

        elif algorithm == RateLimitAlgorithms.TOKEN_BUCKET:
            algorithm_config = TokenBucketConfig(**policy_record.algorithm_config)

        elif algorithm == RateLimitAlgorithms.LEAKY_BUCKET:
            algorithm_config = LeakyBucketConfig(**policy_record.algorithm_config)

        else:
            raise ValueError("Unsupported rate-limiting algorithm")

        return Policy(
            algorithm=algorithm,
            identity_type=identity_type,
            identifier=policy_record.identifier,
            route=policy_record.route,
            resource=resource,
            quota_scope=quota_scope,
            algorithm_config=algorithm_config,
            name=policy_record.name,
            method=policy_record.method,
        )
