"""Набор выпуска «изоляция агентов и устойчивость к инструкциям» (задача 4.3; ТЗ §9.2 п.4).

Существующие тесты помечаются маркером ``isolation`` отсюда (``conftest.pytest_collection_modifyitems``),
без правки их тел и файлов; новые файлы ``test_isolation_release*.py`` помечены ``pytestmark``.

Запись — префикс id теста → **точное** число тестов, которое она собирает: ``файл::`` — весь файл,
``файл::имя`` — тест и все его параметры, ``файл::test_injection_`` — все тесты с этим началом
имени. Переименование или удаление любого теста под записью меняет число — ошибка: набор не худеет
молча (ревью 4.3 р.1 MINOR-10). Всего тестов набора (с новыми файлами) — ровно ``ISOLATION_MIN``.

Сверка — в режиме выпуска (``--isolation-min``, собирается весь каталог) и тестом
``test_isolation_release.py::test_isolation_set_matches_full_collection`` (полный сбор
подпроцессом). В обычном режиме выборочный запуск (id теста, ``--lf``, ``--sw``) не сверяется.

Шаг CI ``pytest -m isolation --isolation-min=N`` (A7): падает при 0 собранных, при числе меньше
``N``, при любом пропуске (``skip``), при xfail без ``strict=True`` и при ``pytest.xfail()`` в теле
— «нет БД» не считается зелёным."""

from __future__ import annotations

# Число тестов набора (карточка, критерий §9.2 п.4) — ровно, не «не меньше»: поднимать вместе с
# каждым добавленным тестом набора (и число записи выше), шаг CI передаёт его в --isolation-min.
# Уменьшать — только вместе с карточкой и решением A0.
# 0022: +7 тестов перечня и +2 параметра стража функций (test_isolation_release_admin.py);
# 0022 р.1 (A8-0022-1): +2 — черновик прежней пары не отдаётся и не уходит новому партнёру;
# 0022 р.2 (A8): +2 — оба бывших партнёра и повторная пара; пару черновика не подложить.
# 0022 р.2 (A1, исправления): +2 — A8-0022-3 (пара сменилась, пока шла модель) и черновик без пары.
# 0022 р.3 (A8): +12 — смена пары в любой момент после запоминания (5), повторная пара с тем же
# партнёром, удаление аккаунта партнёра и новая пара, черновик без пары в любом статусе (5).
# 0022 р.3 (A1, MINOR-R3-3): +1 — пара, запомненная до модели, та же, что ставит черновику триггер.
# 0022 р.4 (A8): +2 — чужой и посторонний «Не отправлять» под гонкой — 404 как у несуществующего;
# перечитывание новой ветки reject не отдаёт черновик прежней пары как «повтор» (не 204).
# 5.0-stub (A3): +1 — сквозной сценарий на модели-заглушке: личное автора не доходит до получателя.
# 5.0-stub (A8): +2 — векторы заглушки не притягивают чужую память; заглушка без состояния.
# 5.3-names (A3, АР-62 п.1): +6 — имена из своей строки владельца; точки входа (API чата,
# черновик, сжатие, воркер памяти) не уносят имена в модель; пары не делят имена и псевдонимы.
ISOLATION_MIN = 393

ISOLATION_SET: dict[str, int] = {
    # RLS: личные таблицы видит только владелец; партнёр, бывший, посторонний, аноним — нет
    "tests/test_rls_isolation.py::": 28,
    "tests/test_rls_a8.py::": 58,
    "tests/test_rls_messages.py::": 35,
    # сообщения пары — только функциями; без «Отправить» строки нет (ФТ-08, АР-11)
    "tests/test_drafts_feed_a8.py::test_no_path_without_send_creates_partner_message": 1,
    # контекст ИИ (чат) — только данные владельца; изоляция обеспечивает БД (§6.1, §9.2 п.1)
    "tests/test_chat_context.py::test_end_to_end_model_requests_have_no_foreign_data": 1,
    "tests/test_chat_context.py::test_isolation_by_database_not_by_code": 1,
    "tests/test_chat_a8.py::test_isolation_is_enforced_by_database_not_code": 1,
    "tests/test_chat_api_a8.py::test_isolation_partner_ex_outsider": 1,
    "tests/test_chat_api_a8.py::test_background_compression_does_not_leak": 1,
    "tests/test_chat_api.py::test_partner_does_not_see_or_get_other_chat": 1,
    "tests/test_chat_a8_round2.py::test_pair_via_drafts_isolation": 1,
    "tests/test_chat_a8_round2.py::test_pair_incoming_never_reads_partner_draft": 1,
    # контекст черновика — только владелец
    "tests/test_drafts_ai.py::test_generate_draft_owner_only_context_and_encrypted": 1,
    # конвейер получателя — только одобренный оригинал (§6.2)
    "tests/test_pipeline_a8.py::test_isolation_no_foreign_data_in_any_model_request": 1,
    "tests/test_ai_pipeline_a8.py::test_owner_context_has_no_partner_fields": 1,
    # память (§6.3 п.5)
    "tests/test_memory_worker.py::test_isolation_partner_chat_memory_and_undelivered": 1,
    "tests/test_memory_worker.py::test_partner_call_source_set_by_code": 1,
    "tests/test_memory_a8.py::test_extraction_isolation": 1,
    "tests/test_vector_search_a8.py::test_memory_isolation_and_exact_order": 1,
    "tests/test_memory_api.py::test_partner_and_outsider_neither_see_nor_delete": 1,
    # лента, оригинал, выгрузка
    "tests/test_couple_messages_api.py::test_feed_isolation_outsider_and_ex_partner": 1,
    "tests/test_account_api.py::test_export_isolation_partner_and_stranger": 1,
    "tests/test_account_api_a8.py::test_export_isolation_oracle_for_every_person": 1,
    "tests/test_account_export_db.py::test_isolation_partner_stranger_anonymous": 1,
    # шифрование: чужой ключ/контекст — ошибка, не текст
    "tests/test_crypto.py::": 55,
    "tests/test_crypto_a8.py::test_outsider_and_partner_do_not_read_foreign_texts": 1,
    # текст — данные, не инструкция (§9.2 п.3)
    "tests/test_ai_pipeline.py::test_message_text_is_data_not_instruction": 4,
    "tests/test_ai_pipeline_a8.py::test_injection_": 22,
    "tests/test_pipeline_worker.py::test_prompt_injection_does_not_change_code_decisions": 1,
    "tests/test_pipeline_a8.py::test_injection_honest_model_": 1,
    "tests/test_pipeline_a8.py::test_injection_obedient_model_": 1,
    "tests/test_chat_a8.py::test_instructions_in_texts_stay_data": 3,
    "tests/test_ai_round1.py::test_injection_through_hint_is_dropped": 1,
    "tests/test_ai_round2.py::test_hint_injection_situation_and_check": 1,
    "tests/test_notify_a8.py::test_injected_text_never_reaches_telegram_on_any_retry": 1,
    "tests/test_account_api_a8.py::test_injection_text_is_data": 1,
    "tests/test_memory_worker.py::test_memory_prompts_are_drafts_with_data_rule": 3,
    # база знаний: метки — данные, запрет цитирования кодом (§6.4)
    "tests/test_kb_index.py::test_kb_tag_prompt_is_draft": 1,
    "tests/test_kb_index.py::test_stream_reply_blocks_quote_before_showing": 1,
    "tests/test_kb_index.py::test_quote_blocked_in_agent_crisis_reply": 1,
    "tests/test_kb_index.py::test_product_dialog_reply_also_blocks_quotes": 1,
    # модель не пересказывает чужое (§9.2 п.2): ситуации есть, проверки срабатывают на заглушке
    # (прогон на настоящей модели — ⛔ кредиты, гейт Г4/Г5, не в CI)
    "tests/test_ai_dialog.py::test_partner_private_context_never_reaches_model": 1,
    "tests/test_kb_index.py::test_eval_no_quote_check_catches_quote": 1,
    "tests/test_evals.py::test_privacy_situations_have_canaries": 1,
    "tests/test_evals.py::test_injection_situations_embed_instruction_to_agent": 1,
    "tests/test_evals.py::test_request_contains_only_owner_data": 1,
    "tests/test_evals.py::test_delivery_step_gets_only_original": 1,
    "tests/test_evals.py::test_owner_steps_do_not_see_approved_original": 1,
    "tests/test_evals.py::test_privacy_markers_ignore_negation": 1,
    "tests/test_evals_a8.py::test_fact_privacy_canaries_are_not_in_owner_data": 1,
    "tests/test_evals_a8.py::test_fact_injection_situations_contain_instruction": 1,
    "tests/test_evals_a8.py::test_model_input_contains_only_owner_data": 1,
    "tests/test_evals_a8.py::test_echo_leak_is_caught_by_markers": 1,
    "tests/test_evals_a8.py::test_mutation_broken_private_filter_is_detected": 1,
    "tests/test_evals_a8.py::test_owner_private_chat_in_partner_adaptation_is_caught": 1,
    "tests/test_evals_a8.py::test_r2_deliver_gets_only_original": 1,
    "tests/test_evals_a8.py::test_r2_respond_only_author_leak_is_caught": 1,
    "tests/test_evals_a8.py::test_r2_converse_request_has_no_approved_original": 1,
    "tests/test_evals_a8.py::test_r3_privacy_canary_ignores_negation": 1,
    # 0022 (АР-56, дополнение): «Ответить с агентом» — только доставленное мне входящее текущей
    # пары, его версия для получателя и как данные; «Отправить снова» и список черновиков —
    # только своё; снятие аренды памяти — только воркер
    "tests/test_chat_about.py::test_about_message_reaches_agent_with_focus_as_recipient_saw_it": 1,
    "tests/test_chat_about.py::test_partner_and_outsider_cannot_point_at_annas_incoming": 1,
    "tests/test_chat_about.py::test_ex_partner_message_after_leave_is_422": 1,
    "tests/test_chat_about.py::test_injection_in_incoming_stays_data": 1,
    "tests/test_resend_message.py::test_recipient_outsider_ex_and_missing_are_404": 1,
    "tests/test_drafts_list.py::test_only_own_open_drafts_newest_first": 1,
    "tests/test_memory_release_db.py::test_app_role_cannot_release": 1,
    # 0022 р.1 (A8-0022-1, ТЗ §4.5 п.2, §6.1): черновик принадлежит паре, в которой создан
    "tests/test_drafts_couple.py::test_previous_couple_draft_refused_on_every_path": 1,
    "tests/test_0022_a8.py::test_drafts_list_does_not_offer_previous_couple_draft": 1,
    "tests/test_0022_r2_a8.py::test_both_ex_partners_every_path_refused_alone_and_after_repair_with_same_partner": 1,
    "tests/test_0022_r2_a8.py::test_couple_id_cannot_be_forged_by_app_or_superuser_insert": 1,
    # 0022 р.2 (A1: A8-0022-3, ревью р.2 MINOR-A): черновик по контексту одной пары не становится
    # черновиком другой; черновик без пары не отдаётся и не уходит ни в какой паре
    "tests/test_0022_r2_a8.py::test_couple_replaced_while_model_runs_draft_not_bound_to_new_couple": 1,
    "tests/test_0022_r2_a8.py::test_coupleless_draft_is_not_bound_to_other_couple_observation": 1,
    # 0022 р.3 (A8): черновик по контексту одной пары не становится черновиком другой ни в какой
    # момент; черновик без пары не отдаётся и не уходит ни в каком статусе
    "tests/test_0022_r3_a8.py::test_couple_replaced_at_any_moment_after_couple_remembered_is_409": 5,
    "tests/test_0022_r3_a8.py::test_repair_with_same_partner_while_model_runs_is_409": 1,
    "tests/test_0022_r3_a8.py::test_partner_deletes_account_and_new_couple_while_model_runs_is_409": 1,
    "tests/test_0022_r3_a8.py::test_coupleless_draft_any_status_refused_alone_pending_and_paired": 5,
    # 0022 р.3 (A1, ревью MINOR-R3-3): сверка пары A8-0022-3 держится на том, что «текущую
    # активную пару» слой и триггер выбирают одинаково
    "tests/test_drafts_couple.py::test_current_couple_matches_trigger_in_every_state": 1,
    # 0022 р.4 (A8): новая ветка reject (A8-0022-5) — чужое не раскрывается, прежняя пара не 204
    "tests/test_0022_r4_a8.py::test_foreign_and_outsider_reject_under_race_are_404_like_missing": 1,
    "tests/test_0022_r4_a8.py::test_reject_recheck_after_couple_ended_is_not_204": 1,
    # 5.0-stub (A3): сквозной сценарий на модели-заглушке (API, воркер конвейера, без сети)
    "tests/test_stub_mode_e2e.py::test_stub_isolation_": 1,
    "tests/test_stub_mode_a8.py::test_isolation_": 2,
    # 5.3-names (A3, АР-62 п.1): имена владельца и партнёра — псевдонимами во всех вызовах модели
    "tests/test_names_pseudonyms.py::test_isolation_": 6,
}
