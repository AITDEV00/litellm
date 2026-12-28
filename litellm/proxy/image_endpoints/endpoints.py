import asyncio
import io
from collections.abc import Mapping, Sequence
from datetime import datetime
from itertools import chain
from types import MappingProxyType
from typing import Annotated, Final, get_type_hints

from fastapi import APIRouter, Depends, File, HTTPException, Request, Response, UploadFile, status
from pydantic import TypeAdapter

import litellm
from litellm.litellm_core_utils.prompt_templates.common_utils import (
    get_str_from_messages,
)
from litellm.proxy._types import *
from litellm.proxy.auth.user_api_key_auth import UserAPIKeyAuth, user_api_key_auth
from litellm.proxy.common_request_processing import (
    ProxyBaseLLMRequestProcessing,
    log_llm_api_exception,
    resolve_litellm_call_id,
    response_cost_with_failed_attempts,
)
from litellm.proxy.common_utils.http_parsing_utils import (
    coerce_numeric_form_fields,
    numeric_form_fields,
    resolve_inference_model,
)
from litellm.proxy.common_utils.meteorjson_response import MeteorJSONResponse
from litellm.proxy.common_utils.openai_error_payload import (
    error_status_code,
    failed_call_headers,
    openai_error_param,
    openai_error_type,
)
from litellm.proxy.hooks.proxy_track_cost_callback import failure_row_response_cost
from litellm.proxy.route_llm_request import route_request
from litellm.types.images.main import ImageEditRequestParams
from litellm.types.llms.openai import ChatCompletionUserMessage

router: Final = APIRouter()
_REQUEST_FIELDS: Final = TypeAdapter(Mapping[str, object])


def _with_image_logging_setup(request_fields: Mapping[str, object]) -> Mapping[str, object]:
    logging_obj, setup_fields = litellm.utils.function_setup(
        original_function="aimage_generation",
        rules_obj=litellm.utils.Rules(),
        start_time=datetime.now(),  # noqa: DTZ005  # Logging subtracts it from naive end times
        is_async_call=True,
        **request_fields,
    )
    return {**setup_fields, "litellm_logging_obj": logging_obj}


IMAGE_EDIT_NUMERIC_FORM_FIELDS: Final = numeric_form_fields(get_type_hints(ImageEditRequestParams))
IMAGE_EDIT_OPTIONAL_FIELD_DEFAULTS: Final = MappingProxyType({"prompt": None, "image": None})

IMAGE_ARRAY_FIELD: Final = "image[]"
MASK_ARRAY_FIELD: Final = "mask[]"
MARKUP_ARRAY_FIELD: Final = "markup[]"
BRACKETED_FILE_FIELDS: Final = frozenset({IMAGE_ARRAY_FIELD, MASK_ARRAY_FIELD, MARKUP_ARRAY_FIELD})


_UPLOAD_COPY_CHUNK_BYTES: Final = 1024 * 1024


class _ReusableUploadFile(io.BytesIO):
    def __init__(self, file_obj: io.BufferedIOBase, name: str | None, content_type: str | None) -> None:
        super().__init__()
        self._file: Final = file_obj
        self.name: Final = name
        self.content_type: Final = content_type

    def read(self, size: int | None = -1, /) -> bytes:
        return self._file.read(-1 if size is None else size)

    def readinto(  # pyright: ignore[reportIncompatibleMethodOverride]  # delegates to underlying stream
        self, buffer: bytearray, /
    ) -> int:
        return self._file.readinto(buffer)

    def seek(self, offset: int, whence: int = 0, /) -> int:
        return self._file.seek(offset, whence)

    def tell(self) -> int:
        return self._file.tell()

    def readable(self) -> bool:
        return self._file.readable()

    def seekable(self) -> bool:
        return self._file.seekable()

    def writable(self) -> bool:
        return self._file.writable()

    def flush(self) -> None:
        self._file.flush()

    def close(self) -> None:
        self._file.close()

    def getvalue(self) -> bytes:
        position: Final = self._file.tell()
        self._file.seek(0)
        try:
            return self._file.read()
        finally:
            self._file.seek(position)


def _set_upload_metadata(body: io.BytesIO, upload: UploadFile) -> None:
    setattr(body, "name", upload.filename)
    setattr(body, "content_type", upload.content_type)


async def uploadfile_to_bytesio(upload: UploadFile) -> io.BytesIO:
    """
    Expose a FastAPI UploadFile as a seekable body with .name/content_type set,
    copying only when the backend file is not seekable.
    """
    file_obj: Final = upload.file
    if file_obj.seekable():
        await upload.seek(0)
        if isinstance(file_obj, io.BytesIO):
            _set_upload_metadata(file_obj, upload)
            return file_obj
        return _ReusableUploadFile(file_obj, upload.filename, upload.content_type)
    buffer: Final = io.BytesIO()
    while chunk := await upload.read(_UPLOAD_COPY_CHUNK_BYTES):
        buffer.write(chunk)
    buffer.seek(0)
    _set_upload_metadata(buffer, upload)
    return buffer


async def batch_to_bytesio(
    uploads: Sequence[UploadFile] | None,
) -> list[io.BytesIO] | None:
    """
    Convert a sequence of UploadFiles to seekable bodies, or None.
    """
    if not uploads:
        return None
    return [await uploadfile_to_bytesio(u) for u in uploads]


@router.post(
    "/v1/images/generations",
    dependencies=[Depends(user_api_key_auth)],
    response_class=MeteorJSONResponse,
    tags=["images"],
)
@router.post(
    "/images/generations",
    dependencies=[Depends(user_api_key_auth)],
    response_class=MeteorJSONResponse,
    tags=["images"],
)
@router.post(
    "/openai/deployments/{model:path}/images/generations",
    dependencies=[Depends(user_api_key_auth)],
    response_class=MeteorJSONResponse,
    tags=["images"],
)  # azure compatible endpoint
async def image_generation(
    request: Request,
    fastapi_response: Response,
    user_api_key_dict: UserAPIKeyAuth = Depends(user_api_key_auth),
    model: str | None = None,
):
    from litellm.proxy.litellm_pre_call_utils import reject_url_valued_destination
    from litellm.proxy.proxy_server import (
        add_litellm_data_to_request,
        general_settings,
        llm_router,
        proxy_config,
        proxy_logging_obj,
        read_request_body,
        user_model,
        version,
    )

    litellm_call_id: Final = resolve_litellm_call_id(request.headers.get("x-litellm-call-id"))
    data = {"litellm_call_id": litellm_call_id}
    try:
        parsed_body: Final = _REQUEST_FIELDS.validate_python(await read_request_body(request))
        data = {**parsed_body, **data}

        # Include original request and headers in the data
        data = await add_litellm_data_to_request(
            data=data,
            request=request,
            general_settings=general_settings,
            user_api_key_dict=user_api_key_dict,
            version=version,
            proxy_config=proxy_config,
        )

        if isinstance(model, str):
            reject_url_valued_destination("model", model)

        data["model"] = resolve_inference_model(
            data.get("model"), general_settings, user_model, model, kind="image_generation"
        )

        ### MODEL ALIAS MAPPING ###
        # check if model name in model alias map
        # get the actual model name
        if data["model"] in litellm.model_alias_map:
            data["model"] = litellm.model_alias_map[data["model"]]

        ### CALL HOOKS ### - modify incoming data / reject request before calling the model
        prompt_value: Final = data.get("prompt")
        if prompt_value is not None:
            # Reformat the image prompt as a chat message so guardrails can process it.
            user_message: Final[ChatCompletionUserMessage] = {
                "role": "user",
                "content": prompt_value,
            }
            data["messages"] = [user_message]
        data = await proxy_logging_obj.pre_call_hook(
            user_api_key_dict=user_api_key_dict, data=data, call_type="image_generation"
        )

        messages: Final = data.get("messages")
        if isinstance(messages, list) and messages:
            data["prompt"] = get_str_from_messages(messages)
        data.pop("messages", None)

        if "prompt" in data:
            data = {**_with_image_logging_setup(data)}  # rebind-ok: the hooks and except block read data

        ## ROUTE TO CORRECT ENDPOINT ##
        llm_call: Final = await route_request(
            data=data,
            route_type="aimage_generation",
            llm_router=llm_router,
            user_model=user_model,
        )
        response = await llm_call

        ### ALERTING ###
        asyncio.create_task(proxy_logging_obj.update_request_status(litellm_call_id=litellm_call_id, status="success"))

        ### CALL HOOKS ### - modify outgoing data (guardrails, otel, etc.)
        response = await proxy_logging_obj.post_call_success_hook(
            data=data, user_api_key_dict=user_api_key_dict, response=response
        )

        ### RESPONSE HEADERS ###
        hidden_params: Final = getattr(response, "_hidden_params", {}) or {}
        model_id: Final = hidden_params.get("model_id", None) or ""
        cache_key: Final = hidden_params.get("cache_key", None) or ""
        api_base: Final = hidden_params.get("api_base", None) or ""
        response_cost: Final = response_cost_with_failed_attempts(
            hidden_params.get("response_cost"), data.get("litellm_logging_obj")
        )
        response_call_id: Final = hidden_params.get("litellm_call_id", None) or ""

        fastapi_response.headers.update(
            ProxyBaseLLMRequestProcessing.get_custom_headers(
                user_api_key_dict=user_api_key_dict,
                model_id=model_id,
                cache_key=cache_key,
                api_base=api_base,
                version=version,
                response_cost=response_cost,
                model_region=getattr(user_api_key_dict, "allowed_model_region", ""),
                call_id=response_call_id,
                request_data=data,
                hidden_params=hidden_params,
            )
        )

        # Call response headers hook (matches base_process_llm_request behavior)
        callback_headers: Final = await proxy_logging_obj.post_call_response_headers_hook(
            data=data,
            user_api_key_dict=user_api_key_dict,
            response=response,
            request_headers=dict(request.headers),
        )
        if callback_headers:
            fastapi_response.headers.update(callback_headers)

        return response
    except Exception as e:
        await proxy_logging_obj.post_call_failure_hook(
            user_api_key_dict=user_api_key_dict, original_exception=e, request_data=data
        )
        log_llm_api_exception(e, litellm_call_id)
        failure_headers: Final = failed_call_headers(
            litellm_call_id, failure_row_response_cost(_REQUEST_FIELDS.validate_python(data))
        )
        if isinstance(e, HTTPException):
            raise ProxyException(
                message=getattr(e, "message", str(e)),
                type=openai_error_type(e, error_status_code(e, status.HTTP_400_BAD_REQUEST)),
                param=openai_error_param(e),
                headers=failure_headers,
                code=error_status_code(e, status.HTTP_400_BAD_REQUEST),
            )
        else:
            error_msg: Final = f"{e}"
            raise ProxyException(
                message=getattr(e, "message", error_msg),
                type=openai_error_type(e, error_status_code(e, 500)),
                param=openai_error_param(e),
                headers=failure_headers,
                openai_code=getattr(e, "code", None),
                code=error_status_code(e, 500),
            )


@router.post(
    "/v1/images/edits",
    dependencies=[Depends(user_api_key_auth)],
    tags=["images"],
)
@router.post(
    "/images/edits",
    dependencies=[Depends(user_api_key_auth)],
    tags=["images"],
)
@router.post(
    "/openai/deployments/{model:path}/images/edits",
    dependencies=[Depends(user_api_key_auth)],
    response_class=MeteorJSONResponse,
    tags=["images"],
)  # azure compatible endpoint
async def image_edit_api(
    request: Request,
    fastapi_response: Response,
    user_api_key_dict: UserAPIKeyAuth = Depends(user_api_key_auth),
    image: Annotated[Sequence[UploadFile] | None, File()] = None,
    image_array: Annotated[Sequence[UploadFile] | None, File(alias=IMAGE_ARRAY_FIELD)] = None,
    mask: Annotated[Sequence[UploadFile] | None, File()] = None,
    mask_array: Annotated[Sequence[UploadFile] | None, File(alias=MASK_ARRAY_FIELD)] = None,
    markup: Annotated[Sequence[UploadFile] | None, File()] = None,
    markup_array: Annotated[Sequence[UploadFile] | None, File(alias=MARKUP_ARRAY_FIELD)] = None,
    model: str | None = None,
):
    """
    Follows the OpenAI Images API spec: https://platform.openai.com/docs/api-reference/images/create

    ```bash
    curl -s -D >(grep -i x-request-id >&2) \
    -o >(jq -r '.data[0].b64_json' | base64 --decode > gift-basket.png) \
    -X POST "http://localhost:4000/v1/images/edits" \
    -H "Authorization: Bearer $LITELLM_MASTER_KEY" \
        -F "model=gpt-image-1" \
        -F "image[]=@soap.png" \
        -F 'prompt=Create a studio ghibli image of this'
    ```
    """
    if image is not None and image_array is not None:
        raise HTTPException(status_code=422, detail="Cannot specify both 'image' and 'image[]'")
    if mask is not None and mask_array is not None:
        raise HTTPException(status_code=422, detail="Cannot specify both 'mask' and 'mask[]'")
    if markup is not None and markup_array is not None:
        raise HTTPException(status_code=422, detail="Cannot specify both 'markup' and 'markup[]'")

    # if image is None:
    #     raise HTTPException(status_code=422, detail="Field required: image")
    # Note: Image is optional for some models (e.g., Bedrock Stability style-transfer)
    # The validation will be done at the model level if image is truly required

    from litellm.proxy.proxy_server import (
        general_settings,
        llm_router,
        proxy_config,
        proxy_logging_obj,
        read_request_body,
        select_data_generator,
        user_api_base,
        user_max_tokens,
        user_model,
        user_request_timeout,
        user_temperature,
        version,
    )

    #########################################################
    # Read request body and convert UploadFiles to BytesIO
    #########################################################
    form_fields: Final = coerce_numeric_form_fields(
        parsed_body=await read_request_body(request=request),
        numeric_fields=IMAGE_EDIT_NUMERIC_FORM_FIELDS,
    )
    data: Final = {
        key: value
        for key, value in chain(IMAGE_EDIT_OPTIONAL_FIELD_DEFAULTS.items(), form_fields.items())
        if key not in BRACKETED_FILE_FIELDS
    }
    image_files: Final = await batch_to_bytesio(image if image is not None else image_array)
    mask_files: Final = await batch_to_bytesio(mask if mask is not None else mask_array)
    markup_files: Final = await batch_to_bytesio(markup if markup is not None else markup_array)
    if image_files:
        data["image"] = image_files
    if mask_files:
        data["mask"] = mask_files
    if markup_files:
        data["markup"] = markup_files[0]

    for _field in ("image", "mask", "markup"):
        if _field in data and isinstance(data[_field], str):
            raise HTTPException(
                status_code=422,
                detail=f"'{_field}' must be provided as a multipart file upload, not a string.",
            )

    #########################################################
    # Process request
    #########################################################

    processor: Final = ProxyBaseLLMRequestProcessing(data=data)
    try:
        return await processor.base_process_llm_request(
            request=request,
            fastapi_response=fastapi_response,
            user_api_key_dict=user_api_key_dict,
            route_type="aimage_edit",
            proxy_logging_obj=proxy_logging_obj,
            llm_router=llm_router,
            general_settings=general_settings,
            proxy_config=proxy_config,
            select_data_generator=select_data_generator,
            model=model,
            user_model=user_model,
            user_temperature=user_temperature,
            user_request_timeout=user_request_timeout,
            user_max_tokens=user_max_tokens,
            user_api_base=user_api_base,
            version=version,
        )
    except Exception as e:
        raise await processor.handle_llm_api_exception(
            e=e,
            user_api_key_dict=user_api_key_dict,
            proxy_logging_obj=proxy_logging_obj,
            version=version,
        )
