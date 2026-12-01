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
      if (settings.url.match(/.+\/problem_get$/)) {
        return settings.success({
          html: window.readFixtures("problem_content.html"),
        });
      } else if (
        settings.url === "/calculate" ||
        settings.url.match(/.+\/goto_position$/) ||
        settings.url.match(/event$/) ||
        settings.url.match(/.+\/problem_(check|reset|show|save)$/)
      ) {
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
