from typing import (
    Optional,
    Generic,
    TypeVar,
    List,
    Annotated,
    Literal,
    Callable,
    Type,
    Any,
)
import inspect
from pydantic import BaseModel, Field
from fastapi import Query
from sqlmodel import desc
from medlogserver.config import Config

from pydantic import BaseModel
from sqlmodel.sql import expression as sqlEpression

config = Config()

from medlogserver.log import get_logger

log = get_logger()

from medlogserver.model._base_model import MedLogBaseModel

GenericMedLogModel = TypeVar("GenericMedLogModel")


# https://docs.pydantic.dev/latest/concepts/models/#generic-models
class PaginatedResponse(BaseModel, Generic[GenericMedLogModel]):
    total_count: Optional[int] = Field(
        default=None,
        description="Total number of items in the database.",
        examples=[300],
    )
    offset: Optional[int] = Field(
        default=0,
        description="Starting position index of the returned items in the dataset.",
        examples=[299],
    )
    count: int = Field(
        description="Number of items returned in the response", examples=[1]
    )
    items: List[GenericMedLogModel] = Field(
        description=f"List of items returned in the response following given criteria"
    )


class QueryParamsInterface:
    """Placeholder class for a the dynamic generated class from create_query_params_class()


    Returns:
        _type_: _description_
    """

    offset: int = 0
    limit: int = 100
    order_by: Optional[str] = None
    order_desc: bool = False
    non_sortable_attributes: List[str] = ["ai_dataversion_id"]

    def __init__(
        self, offset: Optional[int], limit: int, order_by: str, order_desc: bool
    ):
        # This is just a placeholder class to make code completion work. check 'create_query_params_class' for the actuall class generation.
        self.offset = offset
        self.limit = limit
        self.order_by = order_by
        self.order_desc = order_desc

    def order(self, items: List, reverse: bool = False) -> List:
        if self.order_by:
            return sorted(
                items, key=lambda x: getattr(x, self.order_by), reverse=reverse
            )
        else:
            return items

    def append_to_query(
        self,
        sqlmodel_query: sqlEpression.Select[Any],
        ignore_limit: bool = False,
        ignore_order_by: bool = False,
    ):
        sqlmodel_query = sqlmodel_query.offset(self.offset)
        if self.limit and not ignore_limit:
            sqlmodel_query = sqlmodel_query.limit(self.limit)
        if (
            hasattr(self, "order_by")
            and self.order_by is not None
            and not ignore_order_by
        ):
            order_field = self.order_by
            if self.order_desc:
                order_field = desc(self.order_by)
            sqlmodel_query = sqlmodel_query.order_by(order_field)
        return sqlmodel_query


def page_of_assembled_list(
    items: List[GenericMedLogModel], pagination: QueryParamsInterface
) -> PaginatedResponse[GenericMedLogModel]:
    """One page of a list that is put together in Python from several sources, so no single
    query can sort and page it.

    Without `order_by` the items keep the order they come in (`order_desc` reverses it). The
    sort is stable, so items with equal values keep that order too. Empty values come last,
    and first when descending, as PostgreSQL sorts NULL.
    """
    order_by = getattr(pagination, "order_by", None)
    order_desc = getattr(pagination, "order_desc", False)
    if order_by is None:
        ordered = list(reversed(items)) if order_desc else list(items)
    else:

        def empty_values_last(item):
            value = getattr(item, order_by)
            return (value is None, value if value is not None else 0)

        ordered = sorted(items, key=empty_values_last, reverse=order_desc)
    offset = pagination.offset or 0
    page = ordered[offset : offset + pagination.limit] if pagination.limit else ordered[offset:]
    return PaginatedResponse(total_count=len(ordered), offset=offset, count=len(page), items=page)


def create_query_params_class(
    base_class: MedLogBaseModel,
    default_offset: int = QueryParamsInterface.offset,
    default_limit: int = QueryParamsInterface.limit,
    default_order_by_attr: str = None,
    non_sortable_attributes: List[str] = None,
    default_order_desc: bool = False,
) -> Type[QueryParamsInterface]:
    """A FastAPI dependency class for offset, limit, order_by and order_desc of a list.

    `order_by` only accepts field names of `base_class`, so a client can not order by
    arbitrary SQL. Lists that read best newest first set `default_order_desc`.
    """
    if non_sortable_attributes is None:
        non_sortable_attributes = []
    non_sortable_attributes = list(
        set(
            non_sortable_attributes
            + QueryParamsInterface.non_sortable_attributes.copy()
        )
    )

    model_order_by_attributes = tuple(
        [
            attr
            for attr in base_class.model_fields.keys()
            if attr not in non_sortable_attributes and not attr.endswith("_ref")
        ]
    )
    # The lower bounds turn a negative offset or limit into a 422 for every list. Without them
    # the value reaches the SQL query, and PostgreSQL refuses a negative OFFSET or LIMIT with an
    # error that answers 500.
    init_annotations = {
        "offset": Annotated[
            Optional[int],
            Query(
                ge=0,
                description="Specify the starting point for result sets/list",
            ),
        ],
        "limit": Annotated[
            int,
            Query(
                ge=0,
                description="Specify the max amount of result items. 0 means no limit.",
            ),
        ],
        "order_by": Annotated[
            Literal[model_order_by_attributes],
            Query(
                description="Order the result set by this attribute",
            ),
        ],
        "order_desc": Annotated[bool, Query(description="Flip the sorting order")],
    }

    if len(model_order_by_attributes) in [0, 1]:

        def __init__func_wrapper(self, offset, limit):
            self.offset = offset
            self.limit = limit

        # Tim Todo: I can not remember if and why this extra lampda wrapper is needed. check and replace by only the "def" function.
        # (same in "else" branch)
        init_func: Callable = lambda self, offset, limit: __init__func_wrapper(
            self, offset, limit
        )
        del init_annotations["order_by"]
        del init_annotations["order_desc"]
        init_default = (default_offset, default_limit)
    else:

        def __init__func_wrapper(self, offset, limit, order_by, order_desc):
            self.offset = offset
            self.limit = limit
            self.order_by = order_by
            self.order_desc = order_desc

        init_func: Callable = lambda self, offset, limit, order_by, order_desc: (
            __init__func_wrapper(self, offset, limit, order_by, order_desc)
        )
        init_default = (
            default_offset,
            default_limit,
            default_order_by_attr,
            default_order_desc,
        )
    init_func.__defaults__ = init_default
    init_func.__annotations__ = init_annotations

    class_attrs = {
        "__init__": init_func,
        "order": QueryParamsInterface.order,
        "append_to_query": QueryParamsInterface.append_to_query,
    }
    return type(f"{base_class.__name__}QueryParams", (), class_attrs)
