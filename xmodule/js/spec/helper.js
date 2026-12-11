(function () {
  "use strict";

  var origAjax = $.ajax;

  jasmine.getFixtures().fixturesPath += "fixtures";

  jasmine.stubRequests = function () {
    var spy = $.ajax;
    if (!jasmine.isSpy($.ajax)) {
      spy = spyOn($, "ajax");
    }

    return spy.and.callFake(function (settings) {
      if (settings.url.match(/.+\/goto_position$/) || settings.url.match(/event$/)) {
        // Do nothing.
        return {};
      } else if (settings.url.match(new RegExp(jasmine.getFixtures().fixturesPath + ".+", "g"))) {
        return origAjax(settings);
      } else {
        return $.ajax.and.callThrough();
      }
    });
  };

  // Stub jQuery.cookie module.
  $.cookie = jasmine.createSpy("jQuery.cookie").and.returnValue("1.0");

  // # Stub jQuery.qtip module.
  $.fn.qtip = jasmine.createSpy("jQuery.qtip");

  // Stub jQuery.scrollTo module.
  $.fn.scrollTo = jasmine.createSpy("jQuery.scrollTo");
}).call(this);
