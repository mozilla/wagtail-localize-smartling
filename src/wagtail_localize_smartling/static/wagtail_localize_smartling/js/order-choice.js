// Show only the order fields that the chosen "How to send this" option uses,
// on wagtail-localize's submit- and update-translation forms, and take
// "Send now" away once the subtree is included.
//
// wagtail-localize renders every field of a component whatever the choice is,
// so a page sent on its own still shows an order name, a notes textarea and an
// order dropdown. JobForm.clean refuses any of them that is filled in.
// Without this script, ticking "Include subtree" leaves "Send now" selectable,
// and JobForm.clean refuses that pair only after the editor presses the button.
//
// The markup below belongs to wagtail-localize and to Wagtail, so every lookup
// says what it is looking for and gives up quietly when it is not there.
(function () {
    const FIELD_PREFIX = 'component-wagtail_localize_smartling_job-';
    const CHOICE_SELECTOR = `input[type="radio"][name="${FIELD_PREFIX}how_to_send_choice"]`;
    const SUBTREE_CHECKBOX_SELECTOR = 'input[type="checkbox"][name="include_subtree"]';
    const SUBTREE_NOTE_SELECTOR = '[data-subtree-order-note]';
    const ERROR_SELECTOR = '.error-message';
    const SEND_NOW = 'now';
    const NEW_ORDER = 'new';
    const EXISTING_ORDER = 'existing';

    // Due date is in none of these: it belongs to all three options.
    const ORDER_FIELDS = ['new_order_name', 'new_order_notes', 'order'];
    const ORDER_FIELDS_USED_BY_CHOICE = {
        [SEND_NOW]: [],
        [NEW_ORDER]: ['new_order_name', 'new_order_notes'],
        [EXISTING_ORDER]: ['order']
    };

    // Unticking the subtree box restores "Send now" only while this is true,
    // so a choice the editor picked is not overwritten.
    let scriptMovedChoiceOffSendNow = false;

    // True until the editor moves the choice or the subtree box. The errors on
    // screen belong to the refused submission, so a row carrying one starts out
    // visible whatever the choice would do with it. The first such change makes
    // the errors stale, and the choice hides the row again.
    let errorsStillDescribeTheForm = true;

    function getHowToSendChoice() {
        const checkedRadio = document.querySelector(`${CHOICE_SELECTOR}:checked`);
        return checkedRadio ? checkedRadio.value : SEND_NOW;
    }

    function getRadioForChoice(value) {
        return document.querySelector(`${CHOICE_SELECTOR}[value="${value}"]`);
    }

    function getFieldRow(input) {
        // Wagtail wraps each field, and wagtail-localize puts that wrapper in
        // a list item, so hiding the row takes the label with the input.
        return input.closest('li') || input.closest('.w-field__wrapper');
    }

    function showOrderFieldsForChoice() {
        const fieldsTheChoiceUses = ORDER_FIELDS_USED_BY_CHOICE[getHowToSendChoice()] || [];

        ORDER_FIELDS.forEach((fieldName) => {
            const input = document.getElementById(`id_${FIELD_PREFIX}${fieldName}`);
            const row = input && getFieldRow(input);
            if (!row) {
                return;
            }

            // A row carrying an error stays on screen to be fixed, so the choice
            // hides it only once the editor moves the choice or the subtree box.
            const fieldIsInUse =
                fieldsTheChoiceUses.includes(fieldName) ||
                (errorsStillDescribeTheForm && !!row.querySelector(ERROR_SELECTOR));

            row.style.display = fieldIsInUse ? '' : 'none';
            input.disabled = !fieldIsInUse;
        });
    }

    function offerSendNowUnlessSubtreeIncluded() {
        const subtreeCheckbox = document.querySelector(SUBTREE_CHECKBOX_SELECTOR);
        const sendNowRadio = getRadioForChoice(SEND_NOW);
        if (!subtreeCheckbox || !sendNowRadio) {
            return;
        }

        // Django's RadioSelect wraps each radio option in its own div. A div
        // holding more than one is the whole group, and hiding it would take
        // every option off screen.
        let sendNowRow = sendNowRadio.closest('div');
        if (sendNowRow && sendNowRow.querySelectorAll(CHOICE_SELECTOR).length > 1) {
            sendNowRow = null;
        }
        const subtreeNote = document.querySelector(SUBTREE_NOTE_SELECTOR);

        if (subtreeCheckbox.checked) {
            if (sendNowRow) {
                sendNowRow.style.display = 'none';
            }
            sendNowRadio.disabled = true;
            if (subtreeNote) {
                subtreeNote.hidden = false;
            }

            if (sendNowRadio.checked) {
                const newOrderRadio = getRadioForChoice(NEW_ORDER);
                if (newOrderRadio) {
                    newOrderRadio.checked = true;
                    scriptMovedChoiceOffSendNow = true;
                }
            }
        } else {
            if (sendNowRow) {
                sendNowRow.style.display = '';
            }
            sendNowRadio.disabled = false;
            if (subtreeNote) {
                subtreeNote.hidden = true;
            }

            if (scriptMovedChoiceOffSendNow) {
                sendNowRadio.checked = true;
                scriptMovedChoiceOffSendNow = false;
            }
        }
    }

    function updateFormForChoiceAndSubtree() {
        offerSendNowUnlessSubtreeIncluded();
        showOrderFieldsForChoice();
    }

    function onFormChangedByEditor() {
        errorsStillDescribeTheForm = false;
        updateFormForChoiceAndSubtree();
    }

    function onChoiceChanged() {
        scriptMovedChoiceOffSendNow = false;
        onFormChangedByEditor();
    }

    function startWatchingChoiceAndSubtree() {
        const choiceRadios = document.querySelectorAll(CHOICE_SELECTOR);
        if (!choiceRadios.length) {
            return;
        }

        choiceRadios.forEach((radio) => {
            radio.addEventListener('change', onChoiceChanged);
            // Handle the editor's choice to re-pick what the script picked.
            radio.addEventListener('click', onChoiceChanged);
        });

        const subtreeCheckbox = document.querySelector(SUBTREE_CHECKBOX_SELECTOR);
        if (subtreeCheckbox) {
            subtreeCheckbox.addEventListener('change', onFormChangedByEditor);
        }

        updateFormForChoiceAndSubtree();
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', startWatchingChoiceAndSubtree);
    } else {
        startWatchingChoiceAndSubtree();
    }
})();
