$(function () {
    var count = $('#id_count');

    function updateSum() {
        var n = parseInt(count.val(), 10);
        $('#giftCardSum').text(n > 0 ? n * parseInt(count.data('unit-price'), 10) : 0);
    }

    function updateSubmit() {
        var ok = $('#gift-card-privacy').is(':checked') && $('#id_acceptRules').is(':checked');
        $('#gift-card-submit').prop('disabled', !ok);
    }

    count.on('input', updateSum);
    $('#gift-card-privacy, #id_acceptRules').on('change', updateSubmit);
    updateSum();
    updateSubmit();
});
