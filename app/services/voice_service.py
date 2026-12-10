import asyncio
import logging
from typing import Optional, Dict, Any, List

from app.core.security import extract_account_id_from_token
from app.schemas.voice import (
    VoiceCommandRequest,
    VoiceCommandResponse,
    VoiceResponseStatus,
    UrgencyLevel
)
from app.schemas.health_record import CreateHealthRecordPayload, HealthMetricType
from app.schemas.care_request import CreateCareRequestPayload
from app.services.session_manager import session_manager
from app.services.ai_engine import (
    ai_engine,
    _normalize_records_from_params,
    _check_dangerous_vitals,
    convert_glucose_to_dual_units,
    validate_health_record,
)
from app.services.vndoctor_client import vndoctor_client

logger = logging.getLogger(__name__)

METRIC_NAME_VI: Dict[str, str] = {
    "BLOOD_PRESSURE": "huyết áp",
    "BLOOD_GLUCOSE": "đường huyết",
    "HEART_RATE": "nhịp tim",
    "SPO2": "SpO2",
    "TEMPERATURE": "nhiệt độ",
    "WEIGHT": "cân nặng",
    "HEIGHT": "chiều cao",
    "BMI": "BMI",
}

DEFAULT_UNIT_MAP: Dict[str, str] = {
    "BLOOD_PRESSURE": "mmHg",
    "BLOOD_GLUCOSE": "mmol/L",
    "HEART_RATE": "bpm",
    "SPO2": "%",
    "TEMPERATURE": "°C",
    "WEIGHT": "kg",
    "HEIGHT": "cm",
    "BMI": "kg/m²",
}

def _format_metric_number(val: float) -> str:
    return str(int(val)) if float(val).is_integer() else str(val)

def _format_record_summary(metric_type: str, value_numeric: float, secondary_value: Optional[float], unit: str) -> str:
    name_vi = METRIC_NAME_VI.get(metric_type, metric_type)
    if metric_type == "BLOOD_GLUCOSE" and secondary_value is not None:
        return f"{name_vi} ({_format_metric_number(value_numeric)} mmol/L / {_format_metric_number(secondary_value)} mg/dL)"
    detail_val = _format_metric_number(value_numeric)
    if secondary_value is not None:
        detail_val += f"/{_format_metric_number(secondary_value)}"
    return f"{name_vi} ({detail_val} {unit})"

def _build_validation_prompt(rec: Dict[str, Any], issue: Dict[str, Any]) -> str:
    """Tạo câu hỏi xác nhận lại khi phát hiện chỉ số vượt ngưỡng nghi nhầm lẫn."""
    metric_type = str(rec.get("metricType") or "")
    unit = rec.get("unit") or DEFAULT_UNIT_MAP.get(metric_type, "")
    val_num = float(rec["valueNumeric"])
    sec_val = float(rec["secondaryValue"]) if rec.get("secondaryValue") is not None else None
    summary = _format_record_summary(metric_type, val_num, sec_val, unit)

    if metric_type == "BLOOD_GLUCOSE" and issue.get("suggest_mg_dl"):
        return (
            f"Cháu thấy chỉ số {summary} có vẻ bị nhầm lẫn ({issue['reason']}). "
            f"Bác vừa đo theo đơn vị mg/dL hay muốn đọc lại số đo mmol/L giúp cháu ạ?"
        )

    reason = issue.get("reason") or "chỉ số nằm ngoài ngưỡng đo hợp lệ"
    return (
        f"Cháu thấy chỉ số {summary} có vẻ bị nhầm lẫn ({reason}). "
        f"Bác kiểm tra và đọc lại giúp cháu, hoặc nói 'bỏ qua' nếu không muốn lưu chỉ số này nhé ạ."
    )

def _merge_health_records(
    prev_records: List[Dict[str, Any]],
    incoming_records: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Hợp nhất các chỉ số đã có từ phiên trước với chỉ số mới trích xuất (tránh trùng lặp)."""
    if not incoming_records:
        return prev_records
    if not prev_records:
        return incoming_records

    incoming_types = {r.get("metricType") for r in incoming_records if r.get("metricType")}
    merged: List[Dict[str, Any]] = [
        rec for rec in prev_records
        if not rec.get("_invalid")
        and rec.get("valueNumeric") is not None
        and rec.get("metricType") not in incoming_types
    ]
    merged.extend(incoming_records)
    return merged

# Từ điển câu hỏi thích ứng (Dynamic Screening Questions)
SYMPTOM_QUESTIONS: Dict[str, Dict[str, str]] = {
    "đau đầu": {
        "ask_duration": "Dạ cháu nghe rồi ạ. Bác bị đau đầu từ lúc nào, được bao lâu rồi bác?",
        "ask_medication": "Dạ {duration} rồi ạ. Bác đã uống viên thuốc giảm đau nào như Panadol hay nằm nghỉ ngơi chưa bác?",
        "ask_associated": "Bác có bị hoa mắt, buồn nôn hoặc tê bì tay chân kèm theo không ạ?",
        "advise_home": "Dạ nếu mới bị {duration}, bác thử uống một cốc nước ấm, thả lỏng vai gáy và nghỉ ngơi chừng 20-30 phút xem sao nhé. Bác có muốn cháu kết nối Bác sĩ luôn không hay theo dõi thêm ạ?",
        "propose_confirm": "Dạ, tình trạng đau đầu của bác đã {duration_text}{med_text}{assoc_text}. Cháu đề xuất gửi ngay yêu cầu để Bác sĩ xem và liên hệ hỗ trợ bác nhé, bác có đồng ý không ạ?"
    },
    "sốt": {
        "ask_duration": "Dạ bác, bác bắt đầu thấy nóng sốt từ khi nào, được bao lâu rồi ạ?",
        "ask_medication": "Dạ {duration} rồi. Bác có đo được bao nhiêu độ và đã uống viên hạ sốt nào chưa ạ?",
        "ask_associated": "Bác có bị rét run, đau họng, ho nhiều hay mệt lả không ạ?",
        "advise_home": "Dạ nếu mới sốt nhẹ {duration}, bác nên uống nhiều nước ấm hoặc oresol, chườm ấm trán và nách. Bác có muốn cháu gửi phiếu cho Bác sĩ luôn không ạ?",
        "propose_confirm": "Dạ, tình trạng sốt của bác đã {duration_text}{med_text}{assoc_text}. Cháu đề xuất gửi phiếu để Bác sĩ hỗ trợ tư vấn cho bác ngay nhé, bác có muốn gửi không ạ?"
    },
    "đau bụng": {
        "ask_duration": "Dạ bác bị đau bụng từ lúc nào ạ? Bác đau âm ỉ hay quặn từng cơn vậy bác?",
        "ask_medication": "Bác đã uống men tiêu hóa, nước gừng hay xoa dầu gì chưa ạ?",
        "ask_associated": "Bác có bị buồn nôn, đi ngoài hay kèm theo sốt không ạ?",
        "advise_home": "Dạ nếu mới đau nhẹ {duration}, bác thử uống chút nước ấm hoặc gừng ấm và nghỉ ngơi xem sao nhé. Bác có muốn gửi Bác sĩ luôn không ạ?",
        "propose_confirm": "Dạ, tình trạng đau bụng của bác đã {duration_text}{med_text}{assoc_text}. Cháu đề xuất gửi phiếu yêu cầu chăm sóc để Bác sĩ hỗ trợ bác nhé, bác đồng ý chứ ạ?"
    },
    "chóng mặt": {
        "ask_duration": "Dạ bác bị chóng mặt từ bao giờ, có bị từ sáng không ạ?",
        "ask_medication": "Bác đã nằm nghỉ và đo lại huyết áp chưa ạ?",
        "ask_associated": "Bác nhìn mọi thứ có bị xoay tròn hay tối sầm lại không ạ?",
        "advise_home": "Dạ bác nên nằm yên trên giường, tránh thay đổi tư thế đột ngột. Bác có muốn cháu gửi yêu cầu đến Bác sĩ luôn không ạ?",
        "propose_confirm": "Dạ, tình trạng chóng mặt của bác đã {duration_text}{med_text}{assoc_text}. Cháu đề xuất gửi phiếu yêu cầu chăm sóc để Bác sĩ hỗ trợ bác nhé, bác có đồng ý không ạ?"
    },
    "default": {
        "ask_duration": "Dạ cháu nghe rồi ạ. Bác cảm thấy khó chịu như vậy từ lúc nào, được bao lâu rồi ạ?",
        "ask_medication": "Dạ {duration} rồi. Bác đã dùng thuốc gì hay nghỉ ngơi cho đỡ chưa ạ?",
        "ask_associated": "Bác có thấy xuất hiện thêm dấu hiệu bất thường nào khác không ạ?",
        "advise_home": "Dạ nếu mới bị {duration}, bác nên nghỉ ngơi và theo dõi thêm. Bác có muốn cháu gửi yêu cầu đến Bác sĩ luôn không ạ?",
        "propose_confirm": "Dạ, tình trạng khó chịu của bác đã {duration_text}{med_text}{assoc_text}. Cháu đề xuất gửi yêu cầu để Bác sĩ hỗ trợ bác nhé, bác có đồng ý không ạ?"
    }
}

class VoiceService:
    async def process_command(
        self,
        token: str,
        request: VoiceCommandRequest
    ) -> VoiceCommandResponse:
        # 1. Xác định session_id
        user_id = extract_account_id_from_token(token)
        session_id = request.session_id or f"user_sess_{user_id}"

        # 2. Lấy phiên làm việc trước đó
        previous_session = session_manager.get_session(session_id)

        # 3. Phân tích ngữ nghĩa câu nói
        from app.services.ai_engine import _is_negated
        if _is_negated(request.transcript):
            session_manager.clear_session(session_id)
            return VoiceCommandResponse(
                status=VoiceResponseStatus.SUCCESS,
                session_id=session_id,
                urgency=UrgencyLevel.LOW,
                response_message="Thật tuyệt vời ạ! Bác cứ yên tâm nghỉ ngơi nhé. Nếu cần gì bác cứ gọi cháu."
            )

        extraction = await ai_engine.extract_intent_and_slots(
            transcript=request.transcript,
            previous_session=previous_session
        )

        # Nếu đang ở kịch bản hỏi lại chỉ số nghi nhầm lẫn mà LLM trả unknown -> dùng fallback xử lý ngữ cảnh
        if (
            previous_session
            and previous_session.get("validation_step") == "CONFIRM_OR_RETRY_VITAL"
            and extraction.get("intent") == "unknown"
        ):
            extraction = ai_engine._rule_based_parse(request.transcript, previous_session)

        intent = extraction.get("intent")
        urgency = extraction.get("urgency", UrgencyLevel.LOW.value)
        current_params = extraction.get("parameters", {})

        # Trả về lời chúc nếu là câu phủ định (ví dụ "tôi không đau gì cả")
        if extraction.get("friendly_message"):
            session_manager.clear_session(session_id)
            return VoiceCommandResponse(
                status=VoiceResponseStatus.SUCCESS,
                session_id=session_id,
                urgency=UrgencyLevel.LOW,
                response_message=extraction["friendly_message"]
            )

        # ============================================================
        # 4. XỬ LÝ 🔴 URGENT: NGUY HIỂM TÍNH MẠNG -> GỌI API NGAY LẬP TỨC
        # (Chỉ số sức khỏe bất thường vẫn đi qua _handle_health_record để lưu & cảnh báo)
        # ============================================================
        if (urgency == UrgencyLevel.URGENT.value or urgency == "URGENT") and intent != "create_health_record":
            return await self._handle_urgent_care_request(token, session_id, request, current_params)

        # ============================================================
        # 5. XỬ LÝ XÁC NHẬN (CONFIRMATION) CHO TẦNG MODERATE
        # ============================================================
        if intent == "confirmation":
            return await self._handle_confirmation(token, session_id, request, previous_session, current_params)

        # ============================================================
        # 6. XỬ LÝ ĐO CHỈ SỐ SỨC KHỎE (create_health_record)
        # ============================================================
        if intent == "create_health_record":
            return await self._handle_health_record(token, session_id, request, previous_session, current_params, urgency)

        # ============================================================
        # 7. XỬ LÝ SÀNG LỌC TRIỆU CHỨNG 🟡 MODERATE (Adaptive Screening)
        # ============================================================
        if intent == "create_care_request":
            return await self._handle_moderate_screening(token, session_id, request, previous_session, current_params)

        # ============================================================
        # 8. Ý ĐỊNH CHƯA RÕ (UNKNOWN_INTENT)
        # ============================================================
        return VoiceCommandResponse(
            status=VoiceResponseStatus.UNKNOWN_INTENT,
            session_id=session_id,
            urgency=UrgencyLevel.LOW,
            response_message="Cháu chưa hiểu rõ yêu cầu. Bác muốn lưu chỉ số sức khỏe (như huyết áp, đường huyết) hay cần gửi yêu cầu để bác sĩ hỗ trợ ạ?"
        )

    # ----------------------------------------------------------------
    # SUB-HANDLERS
    # ----------------------------------------------------------------

    async def _handle_urgent_care_request(
        self,
        token: str,
        session_id: str,
        request: VoiceCommandRequest,
        params: Dict[str, Any]
    ) -> VoiceCommandResponse:
        """Xử lý trường hợp cấp cứu khẩn cấp: GỌI API TỨC THÌ, KHÔNG HỎI"""
        subscription_id = (
            request.context.subscription_id if request.context and request.context.subscription_id
            else await vndoctor_client.get_active_subscription_id(token)
        )

        if not subscription_id:
            return VoiceCommandResponse(
                status=VoiceResponseStatus.ERROR,
                session_id=session_id,
                urgency=UrgencyLevel.URGENT,
                response_message="Tài khoản của bác hiện chưa có gói chăm sóc sức khỏe active để gửi yêu cầu hỗ trợ khẩn cấp."
            )

        title = params.get("title") or f"KHẨN CẤP: {request.transcript[:60]}"
        description = f"🚨 YÊU CẦU CẤP CỨU KHẨN CẤP\nLời nói bệnh nhân: \"{request.transcript}\"\nMức độ: NGUY HIỂM TÍNH MẠNG."

        payload = CreateCareRequestPayload(
            subscriptionId=subscription_id,
            title=title,
            description=description
        )

        try:
            res = await vndoctor_client.create_care_request(token, payload)
            session_manager.clear_session(session_id)
            session_manager.record_action(session_id, "create_care_request", title)
            return VoiceCommandResponse(
                status=VoiceResponseStatus.SUCCESS,
                session_id=session_id,
                intent="create_care_request",
                urgency=UrgencyLevel.URGENT,
                response_message="Cháu đã gửi tín hiệu hỗ trợ KHẨN CẤP đến Bác sĩ và đội ngũ y tế. Bác hãy giữ bình tĩnh, ngồi nghỉ tựa lưng và chờ Bác sĩ liên hệ ngay nhé!",
                api_result=res
            )
        except Exception as e:
            return VoiceCommandResponse(
                status=VoiceResponseStatus.ERROR,
                session_id=session_id,
                urgency=UrgencyLevel.URGENT,
                response_message=f"Đã xảy ra lỗi khi gửi yêu cầu khẩn cấp: {str(e)}"
            )

    async def _handle_confirmation(
        self,
        token: str,
        session_id: str,
        request: VoiceCommandRequest,
        previous_session: Optional[Dict[str, Any]],
        current_params: Dict[str, Any]
    ) -> VoiceCommandResponse:
        """Xử lý câu trả lời Xác nhận (ừ, gửi đi / không, thôi)"""
        confirmed = current_params.get("confirmed", True)

        if previous_session and previous_session.get("validation_step") == "CONFIRM_OR_RETRY_VITAL":
            if not confirmed:
                session_manager.clear_session(session_id)
                return VoiceCommandResponse(
                    status=VoiceResponseStatus.SUCCESS,
                    session_id=session_id,
                    intent="create_health_record",
                    urgency=UrgencyLevel.LOW,
                    response_message="Dạ vâng, cháu đã bỏ qua chỉ số vừa rồi ạ. Khi nào cần lưu lại bác cứ đọc cho cháu nhé!"
                )

        if not previous_session or previous_session.get("intent") != "create_care_request":
            session_manager.clear_session(session_id)
            return VoiceCommandResponse(
                status=VoiceResponseStatus.SUCCESS,
                session_id=session_id,
                urgency=UrgencyLevel.LOW,
                response_message="Dạ vâng, bác cần cháu hỗ trợ thêm điều gì nữa không ạ?"
            )

        # Bệnh nhân từ chối -> Không gọi API
        if not confirmed:
            session_manager.clear_session(session_id)
            return VoiceCommandResponse(
                status=VoiceResponseStatus.SUCCESS,
                session_id=session_id,
                urgency=UrgencyLevel.LOW,
                response_message="Dạ vâng, bác cứ nghỉ ngơi theo dõi thêm nhé. Bất cứ khi nào thấy mệt hơn hoặc cần Bác sĩ, bác cứ gọi cháu nhé!"
            )

        # Bệnh nhân ĐỒNG Ý -> Đóng gói phiếu gửi Bác sĩ
        p = previous_session.get("parameters", {})
        sym = p.get("primary_symptom", "khó chịu")
        duration = p.get("duration", "Chưa rõ thời gian")
        med = p.get("medication", "Chưa dùng thuốc")
        assoc = ", ".join(p.get("associated_symptoms", [])) if p.get("associated_symptoms") else "Không có"

        title = f"{sym.capitalize()} (khởi phát: {duration})"
        if p.get("associated_symptoms"):
            title += f" kèm {assoc}"

        description = (
            f"📋 THÔNG TIN BỆNH SỬ SƠ BỘ (Tự động ghi nhận qua giọng nói):\n"
            f"- Triệu chứng chính: {sym.capitalize()}\n"
            f"- Thời gian khởi phát / kéo dài: {duration}\n"
            f"- Thuốc / can thiệp đã dùng: {med}\n"
            f"- Dấu hiệu đi kèm: {assoc}\n"
            f"- Đánh giá: Bệnh nhân đã được sàng lọc sơ bộ và đồng ý kết nối Bác sĩ chuyên khoa."
        )

        subscription_id = (
            request.context.subscription_id if request.context and request.context.subscription_id
            else previous_session.get("subscription_id") or await vndoctor_client.get_active_subscription_id(token)
        )

        if not subscription_id:
            return VoiceCommandResponse(
                status=VoiceResponseStatus.ERROR,
                session_id=session_id,
                response_message="Tài khoản của bác hiện chưa có gói chăm sóc sức khỏe active để gửi yêu cầu."
            )

        payload = CreateCareRequestPayload(
            subscriptionId=subscription_id,
            title=title[:255],
            description=description
        )

        try:
            res = await vndoctor_client.create_care_request(token, payload)
            session_manager.clear_session(session_id)
            session_manager.record_action(session_id, "create_care_request", title)
            return VoiceCommandResponse(
                status=VoiceResponseStatus.SUCCESS,
                session_id=session_id,
                intent="create_care_request",
                urgency=UrgencyLevel.MODERATE,
                response_message="Dạ cháu đã gửi thông tin bệnh sử chi tiết đến Bác sĩ phụ trách rồi ạ. Trong lúc chờ Bác sĩ liên hệ, bác hãy nghỉ ngơi ở nơi thoáng mát và tránh nhìn vào màn hình nhé!",
                api_result=res
            )
        except Exception as e:
            return VoiceCommandResponse(
                status=VoiceResponseStatus.ERROR,
                session_id=session_id,
                response_message=f"Đã xảy ra lỗi khi gửi yêu cầu chăm sóc: {str(e)}"
            )

    async def _handle_moderate_screening(
        self,
        token: str,
        session_id: str,
        request: VoiceCommandRequest,
        previous_session: Optional[Dict[str, Any]],
        current_params: Dict[str, Any]
    ) -> VoiceCommandResponse:
        """Quy trình sàng lọc sơ bộ thích ứng (Adaptive Screening Multi-turn Dialogue)"""
        # Hợp nhất dữ liệu phiên trước và phiên hiện tại
        merged_params = {}
        if previous_session and previous_session.get("intent") == "create_care_request":
            merged_params = previous_session.get("parameters", {}).copy()

        for k, v in current_params.items():
            if v is not None:
                if k == "associated_symptoms" and isinstance(v, list):
                    prev_assoc = merged_params.get("associated_symptoms", [])
                    merged_params[k] = list(set(prev_assoc + v))
                else:
                    merged_params[k] = v

        primary_sym = merged_params.get("primary_symptom") or "khó chịu"
        q_dict = SYMPTOM_QUESTIONS.get(primary_sym, SYMPTOM_QUESTIONS["default"])

        duration = merged_params.get("duration")
        is_prolonged = merged_params.get("is_prolonged")
        medication = merged_params.get("medication")
        med_relief = merged_params.get("medication_relief")
        assoc_syms = merged_params.get("associated_symptoms", [])

        # Kiểm tra điều kiện đủ để CHỐT HỎI KẾT NỐI BÁC SĨ (AWAITING_CONFIRMATION):
        # 1. Kéo dài >= 1 tiếng / từ sáng / nhiều ngày (is_prolonged == True)
        # 2. Hoặc đã uống thuốc mà không đỡ (med_relief == False)
        # 3. Hoặc có từ 2 triệu chứng trở lên (có assoc_syms)
        should_propose = (
            (is_prolonged is True and (medication or len(assoc_syms) > 0)) or
            (med_relief is False) or
            (is_prolonged is True and duration is not None)
        )

        if should_propose:
            # Soạn câu hỏi chốt xác nhận
            dur_text = f"kéo dài {duration}" if duration else "kéo dài"
            med_text = f", uống thuốc chưa đỡ" if (med_relief is False or medication) else ""
            assoc_text = f" và kèm {', '.join(assoc_syms)}" if assoc_syms else ""

            msg = q_dict["propose_confirm"].format(
                duration_text=dur_text,
                med_text=med_text,
                assoc_text=assoc_text
            )

            # Lưu session ở bước chờ xác nhận
            session_manager.save_session(session_id, {
                "intent": "create_care_request",
                "screening_step": "AWAITING_CONFIRMATION",
                "parameters": merged_params,
                "subscription_id": request.context.subscription_id if request.context else None
            })

            return VoiceCommandResponse(
                status=VoiceResponseStatus.PENDING_CONFIRMATION,
                session_id=session_id,
                intent="create_care_request",
                urgency=UrgencyLevel.MODERATE,
                collected_data=merged_params,
                response_message=msg
            )

        # Nếu bệnh nhân mới bị nhẹ (< 30 phút, chưa dùng gì)
        if is_prolonged is False and duration:
            msg = q_dict["advise_home"].format(duration=duration)
            session_manager.save_session(session_id, {
                "intent": "create_care_request",
                "screening_step": "ADVISE_HOME",
                "parameters": merged_params
            })
            return VoiceCommandResponse(
                status=VoiceResponseStatus.PENDING_CONFIRMATION,
                session_id=session_id,
                intent="create_care_request",
                urgency=UrgencyLevel.LOW,
                collected_data=merged_params,
                response_message=msg
            )

        # Nếu chưa có thông tin thời gian -> Hỏi thời gian (Bước 1)
        if not duration:
            msg = q_dict["ask_duration"]
            session_manager.save_session(session_id, {
                "intent": "create_care_request",
                "screening_step": "ASK_DURATION",
                "parameters": merged_params
            })
            return VoiceCommandResponse(
                status=VoiceResponseStatus.NEED_MORE_INFO,
                session_id=session_id,
                intent="create_care_request",
                urgency=UrgencyLevel.MODERATE,
                missing_fields=["duration"],
                collected_data=merged_params,
                response_message=msg
            )

        # Đã có thời gian nhưng chưa có thông tin thuốc/xử trí -> Hỏi thuốc (Bước 2)
        if not medication:
            msg = q_dict["ask_medication"].format(duration=duration)
            session_manager.save_session(session_id, {
                "intent": "create_care_request",
                "screening_step": "ASK_MEDICATION",
                "parameters": merged_params
            })
            return VoiceCommandResponse(
                status=VoiceResponseStatus.NEED_MORE_INFO,
                session_id=session_id,
                intent="create_care_request",
                urgency=UrgencyLevel.MODERATE,
                missing_fields=["medication"],
                collected_data=merged_params,
                response_message=msg
            )

        # Mặc định chuyển sang xác nhận
        msg = q_dict["propose_confirm"].format(
            duration_text=f"kéo dài {duration}",
            med_text=f", đã dùng {medication}",
            assoc_text=""
        )
        session_manager.save_session(session_id, {
            "intent": "create_care_request",
            "screening_step": "AWAITING_CONFIRMATION",
            "parameters": merged_params
        })
        return VoiceCommandResponse(
            status=VoiceResponseStatus.PENDING_CONFIRMATION,
            session_id=session_id,
            intent="create_care_request",
            urgency=UrgencyLevel.MODERATE,
            collected_data=merged_params,
            response_message=msg
        )

    async def _handle_health_record(
        self,
        token: str,
        session_id: str,
        request: VoiceCommandRequest,
        previous_session: Optional[Dict[str, Any]],
        current_params: Dict[str, Any],
        urgency: str
    ) -> VoiceCommandResponse:
        """Xử lý ghi nhận một hoặc nhiều chỉ số sức khỏe trong cùng 1 câu nói."""
        health_profile_id = (
            request.context.health_profile_id if request.context and request.context.health_profile_id
            else previous_session.get("health_profile_id") if previous_session else None
        )

        incoming_records = _normalize_records_from_params(current_params)
        prev_records = (
            _normalize_records_from_params(previous_session.get("parameters"))
            if previous_session and previous_session.get("intent") == "create_health_record"
            else []
        )
        records = _merge_health_records(prev_records, incoming_records)
        valid_records = [r for r in records if r.get("metricType")]

        if not valid_records:
            session_manager.save_session(session_id, {
                "intent": "create_health_record",
                "parameters": {"records": []},
                "health_profile_id": health_profile_id
            })
            return VoiceCommandResponse(
                status=VoiceResponseStatus.NEED_MORE_INFO,
                session_id=session_id,
                intent="create_health_record",
                missing_fields=["metricType"],
                collected_data={"records": []},
                response_message="Bác muốn ghi nhận chỉ số nào ạ? Ví dụ như huyết áp, nhịp tim hay đường huyết?"
            )

        if current_params.get("retry_requested"):
            session_manager.save_session(session_id, {
                "intent": "create_health_record",
                "validation_step": "CONFIRM_OR_RETRY_VITAL",
                "parameters": {"records": valid_records},
                "health_profile_id": health_profile_id
            })
            return VoiceCommandResponse(
                status=VoiceResponseStatus.NEED_MORE_INFO,
                session_id=session_id,
                intent="create_health_record",
                urgency=UrgencyLevel.MODERATE,
                missing_fields=["valueNumeric"],
                collected_data={"records": valid_records},
                response_message="Dạ vâng, bác cứ đo hoặc kiểm tra lại rồi đọc số chính xác giúp cháu nhé!"
            )

        complete_records = [r for r in valid_records if r.get("valueNumeric") is not None]
        incomplete_records = [r for r in valid_records if r.get("valueNumeric") is None]

        if not complete_records:
            session_manager.save_session(session_id, {
                "intent": "create_health_record",
                "parameters": {"records": valid_records},
                "health_profile_id": health_profile_id
            })
            first_missing_type = str(incomplete_records[0].get("metricType"))
            metric_name_vi = METRIC_NAME_VI.get(first_missing_type, first_missing_type)
            return VoiceCommandResponse(
                status=VoiceResponseStatus.NEED_MORE_INFO,
                session_id=session_id,
                intent="create_health_record",
                missing_fields=["valueNumeric"],
                collected_data={"records": valid_records},
                response_message=f"Bác vừa đo chỉ số {metric_name_vi} được bao nhiêu ạ?"
            )

        # Kiểm tra validate từng chỉ số đủ dữ liệu (tạo kịch bản hỏi lại nếu nghi nhầm lẫn)
        valid_complete_records: List[Dict[str, Any]] = []
        invalid_records_with_issues: List[tuple[Dict[str, Any], Dict[str, Any]]] = []
        for rec in complete_records:
            issue = validate_health_record(rec)
            if issue is not None:
                flagged = dict(rec)
                flagged["_invalid"] = True
                invalid_records_with_issues.append((flagged, issue))
            else:
                valid_complete_records.append(rec)

        invalid_records = [item[0] for item in invalid_records_with_issues]

        if not valid_complete_records and invalid_records_with_issues:
            pending_records = invalid_records + incomplete_records
            session_manager.save_session(session_id, {
                "intent": "create_health_record",
                "validation_step": "CONFIRM_OR_RETRY_VITAL",
                "parameters": {"records": pending_records},
                "health_profile_id": health_profile_id
            })
            first_invalid, first_issue = invalid_records_with_issues[0]
            return VoiceCommandResponse(
                status=VoiceResponseStatus.NEED_MORE_INFO,
                session_id=session_id,
                intent="create_health_record",
                urgency=UrgencyLevel.MODERATE,
                missing_fields=["valueNumeric"],
                collected_data={"records": pending_records},
                response_message=_build_validation_prompt(first_invalid, first_issue)
            )

        if not health_profile_id:
            if invalid_records_with_issues:
                pending_records = valid_complete_records + invalid_records + incomplete_records
                session_manager.save_session(session_id, {
                    "intent": "create_health_record",
                    "validation_step": "CONFIRM_OR_RETRY_VITAL",
                    "parameters": {"records": pending_records}
                })
                first_invalid, first_issue = invalid_records_with_issues[0]
                return VoiceCommandResponse(
                    status=VoiceResponseStatus.NEED_MORE_INFO,
                    session_id=session_id,
                    intent="create_health_record",
                    urgency=UrgencyLevel.MODERATE,
                    missing_fields=["valueNumeric"],
                    collected_data={"records": pending_records},
                    response_message=_build_validation_prompt(first_invalid, first_issue)
                )

            session_manager.save_session(session_id, {
                "intent": "create_health_record",
                "parameters": {"records": valid_records}
            })
            return VoiceCommandResponse(
                status=VoiceResponseStatus.NEED_MORE_INFO,
                session_id=session_id,
                intent="create_health_record",
                missing_fields=["healthProfileId"],
                collected_data={"records": valid_records},
                response_message="Bác muốn lưu chỉ số này vào hồ sơ sức khỏe của ai ạ? Bác vui lòng chọn hồ sơ trên màn hình nhé."
            )

        # Xây dựng payload cho tất cả các chỉ số hợp lệ
        payloads: List[CreateHealthRecordPayload] = []
        build_errors: List[str] = []
        has_urgent = False

        for rec in valid_complete_records:
            metric_type = str(rec["metricType"])
            try:
                metric_enum = HealthMetricType(metric_type)
                val_num = float(rec["valueNumeric"])
                sec_val = float(rec["secondaryValue"]) if rec.get("secondaryValue") is not None else None
            except (ValueError, TypeError) as e:
                build_errors.append(f"{METRIC_NAME_VI.get(metric_type, metric_type)}: dữ liệu không hợp lệ ({e})")
                continue

            unit = rec.get("unit") or DEFAULT_UNIT_MAP.get(metric_type, "")
            if metric_type == "BLOOD_GLUCOSE":
                val_num, sec_val, unit = convert_glucose_to_dual_units(val_num, unit)

            if _check_dangerous_vitals(metric_type, val_num, sec_val):
                has_urgent = True

            note = rec.get("note") or "Ghi nhận qua giọng nói"
            payloads.append(CreateHealthRecordPayload(
                healthProfileId=health_profile_id,
                metricType=metric_enum,
                valueNumeric=val_num,
                secondaryValue=sec_val,
                unit=unit,
                note=note
            ))

        # Gọi BE VN Doctor song song cho từng chỉ số
        api_responses = await asyncio.gather(
            *(vndoctor_client.create_health_record(token, p) for p in payloads),
            return_exceptions=True
        )

        succeeded_results: List[Dict[str, Any]] = []
        saved_summaries: List[str] = []
        errors: List[str] = list(build_errors)

        for payload, res in zip(payloads, api_responses):
            summary = _format_record_summary(
                payload.metricType.value,
                payload.valueNumeric,
                payload.secondaryValue,
                payload.unit
            )
            if isinstance(res, Exception):
                errors.append(f"{summary}: {str(res)}")
            elif isinstance(res, dict):
                succeeded_results.append(res)
                saved_summaries.append(summary)

        warning_text = (
            " Lưu ý: Có chỉ số đang ở mức NGUY HIỂM, bác hãy nghỉ ngơi và liên hệ bác sĩ nếu thấy khó chịu ạ."
            if has_urgent else ""
        )
        response_urgency = (
            UrgencyLevel.URGENT if has_urgent
            else UrgencyLevel(urgency) if urgency in UrgencyLevel.__members__
            else UrgencyLevel.MODERATE
        )
        packed_api_result: Optional[Dict[str, Any]] = None
        if succeeded_results:
            packed_api_result = (
                succeeded_results[0] if len(succeeded_results) == 1 and not errors
                else {
                    "count": len(succeeded_results),
                    "records": succeeded_results,
                    **({"errors": errors} if errors else {})
                }
            )

        # Nếu có chỉ số nghi nhầm lẫn (vượt ngưỡng validate) -> lưu vào session để hỏi xác nhận/đọc lại
        if invalid_records_with_issues:
            pending_records = invalid_records + incomplete_records
            session_manager.save_session(session_id, {
                "intent": "create_health_record",
                "validation_step": "CONFIRM_OR_RETRY_VITAL",
                "parameters": {"records": pending_records},
                "health_profile_id": health_profile_id
            })
            first_invalid, first_issue = invalid_records_with_issues[0]
            prefix = f"Đã lưu chỉ số {', '.join(saved_summaries)}. " if saved_summaries else ""
            return VoiceCommandResponse(
                status=VoiceResponseStatus.NEED_MORE_INFO,
                session_id=session_id,
                intent="create_health_record",
                urgency=response_urgency,
                missing_fields=["valueNumeric"],
                collected_data={"records": pending_records, "saved": saved_summaries},
                api_result=packed_api_result,
                api_results=succeeded_results or None,
                response_message=f"{prefix}{_build_validation_prompt(first_invalid, first_issue)}{warning_text}"
            )

        # Nếu còn chỉ số khác trong cùng câu chưa có giá trị -> lưu lại phần thiếu vào session để hỏi tiếp
        if incomplete_records:
            session_manager.save_session(session_id, {
                "intent": "create_health_record",
                "parameters": {"records": incomplete_records},
                "health_profile_id": health_profile_id
            })
            first_missing_type = str(incomplete_records[0].get("metricType"))
            missing_name_vi = METRIC_NAME_VI.get(first_missing_type, first_missing_type)
            prefix = f"Đã lưu chỉ số {', '.join(saved_summaries)}. " if saved_summaries else ""
            return VoiceCommandResponse(
                status=VoiceResponseStatus.NEED_MORE_INFO,
                session_id=session_id,
                intent="create_health_record",
                urgency=response_urgency,
                missing_fields=["valueNumeric"],
                collected_data={"records": incomplete_records, "saved": saved_summaries},
                api_result=packed_api_result,
                api_results=succeeded_results or None,
                response_message=f"{prefix}Bác vừa đo chỉ số {missing_name_vi} được bao nhiêu ạ?{warning_text}"
            )

        if succeeded_results:
            session_manager.clear_session(session_id)
            if len(saved_summaries) == 1 and not errors:
                msg = f"Đã lưu thành công chỉ số {saved_summaries[0]} vào hồ sơ sức khỏe.{warning_text}"
            elif not errors:
                msg = f"Đã lưu thành công {len(saved_summaries)} chỉ số: {', '.join(saved_summaries)} vào hồ sơ sức khỏe.{warning_text}"
            else:
                msg = (
                    f"Đã lưu thành công {len(saved_summaries)} chỉ số ({', '.join(saved_summaries)}), "
                    f"nhưng gặp lỗi với {len(errors)} chỉ số: {'; '.join(errors)}.{warning_text}"
                )

            return VoiceCommandResponse(
                status=VoiceResponseStatus.SUCCESS,
                session_id=session_id,
                intent="create_health_record",
                urgency=response_urgency,
                collected_data={"records": valid_complete_records},
                response_message=msg,
                api_result=packed_api_result,
                api_results=succeeded_results
            )

        return VoiceCommandResponse(
            status=VoiceResponseStatus.ERROR,
            session_id=session_id,
            intent="create_health_record",
            urgency=response_urgency,
            response_message=f"Đã xảy ra lỗi khi lưu vào hệ thống: {'; '.join(errors)}"
        )

voice_service = VoiceService()
